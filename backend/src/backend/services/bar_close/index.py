"""Route completed-bar uploads to the matching analysis pipeline.

Legacy single-trigger service (BarCloseEventService) kept for backward compatibility
with the emergency fallback path (GB_AI_ARCHITECTURE_MODE=legacy_single_layer).
The hardcoded TRIGGER_TIMEFRAME constant has been replaced by BarCloseRouter
(see router.py) which provides account-level dynamic routing (Spec §4.1).
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Awaitable, Callable

from backend.persistence.store import EaStore

AnalysisTrigger = Callable[[str, str, str, str], Awaitable[None] | None]

# TRIGGER_TIMEFRAME removed — dynamic routing now handled by BarCloseRouter (Spec §4.1).
# Legacy default preserved as a module-level fallback only for internal helpers that
# haven't migrated yet. Do NOT use in new code.
_LEGACY_DEFAULT_TRIGGER_TF = "M15"


class BarCloseEventService:
    def __init__(
        self,
        store: EaStore,
        llm_trigger: AnalysisTrigger | None = None,
        technical_trigger: AnalysisTrigger | None = None,
        trigger_timeframe: str = _LEGACY_DEFAULT_TRIGGER_TF,
    ) -> None:
        self._store = store
        self._llm_trigger = llm_trigger
        self._technical_trigger = technical_trigger
        self._trigger_timeframe = trigger_timeframe
        self._tasks: set[asyncio.Future[None]] = set()
        self._logger = logging.getLogger("goldbot.bar_close")

    async def dispatch(self, account_id: str, symbol: str, timeframe: str, bar_time: str) -> bool:
        normalized_timeframe = timeframe.strip().upper()
        trigger = self._trigger_for(normalized_timeframe)
        normalized_bar_time = bar_time.strip()
        if trigger is None or not normalized_bar_time:
            return False

        claimed = await self._store.claim_bar_close_event(
            account_id,
            symbol.strip().upper(),
            normalized_timeframe,
            normalized_bar_time,
        )
        if not claimed:
            return False

        try:
            pending = trigger(account_id, symbol.strip().upper(), normalized_timeframe, normalized_bar_time)
        except Exception:
            self._logger.exception(
                "bar-close trigger failed account=%s symbol=%s timeframe=%s bar_time=%s",
                account_id,
                symbol,
                normalized_timeframe,
                normalized_bar_time,
            )
            return True

        if inspect.isawaitable(pending):
            task = asyncio.ensure_future(pending)
            self._tasks.add(task)
            task.add_done_callback(self._on_task_done)
        return True

    def _trigger_for(self, timeframe: str) -> AnalysisTrigger | None:
        if timeframe == self._trigger_timeframe:
            return self._llm_trigger
        return None

    def _on_task_done(self, task: asyncio.Future[None]) -> None:
        self._tasks.discard(task)
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            self._logger.error("bar-close analysis task failed", exc_info=error)
