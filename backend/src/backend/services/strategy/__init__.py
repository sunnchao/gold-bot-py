"""双层架构战略层服务导出（Spec §1 / §2 / §4 / §5 / §6）。

注意：`runtime` 会反向依赖 `services.patrol.pipeline`（装配巡检层），而
`patrol.pipeline` / `patrol.reconcile` 又要从本包取 `plan_cache` / `htf_cache`。
若包初始化时无条件导入 `runtime`，`import backend.services.patrol.pipeline`
就会走进 "partially initialized module" 循环导入。
因此 runtime / internal_routes 相关符号改为 PEP 562 惰性导出。
"""

from backend.services.strategy.htf_cache import HtfStructureRefreshService, load_bars_ascending
from backend.services.strategy.plan_cache import (
    StrategyPlanStateManager,
    create_redis_client_if_configured,
)
from backend.services.strategy.service import StrategicReviewService
from backend.services.strategy.skills_registry import StrategySkill, StrategySkillRegistry
from backend.services.strategy.tool_registry import (
    StrategyToolRegistry,
    StrategyToolSpec,
    create_default_strategy_tool_registry,
)
from backend.services.strategy.validator import validate_strategy_plan

__all__ = [
    "DualLayerRuntime",
    "HtfStructureRefreshService",
    "PATROL_MODEL",
    "STRATEGIC_MODEL",
    "StrategicReviewService",
    "StrategyPlanStateManager",
    "StrategySkill",
    "StrategySkillRegistry",
    "StrategyToolRegistry",
    "StrategyToolSpec",
    "create_default_strategy_tool_registry",
    "create_dual_layer_runtime",
    "create_pi_internal_router",
    "create_redis_client_if_configured",
    "load_bars_ascending",
    "validate_strategy_plan",
]

_LAZY_RUNTIME_EXPORTS = frozenset(
    {"DualLayerRuntime", "PATROL_MODEL", "STRATEGIC_MODEL", "create_dual_layer_runtime"}
)
_LAZY_INTERNAL_ROUTE_EXPORTS = frozenset({"create_pi_internal_router"})


def __getattr__(name: str) -> object:
    """PEP 562：runtime / internal_routes 惰性导入，打断 patrol ↔ strategy 循环。"""
    if name in _LAZY_RUNTIME_EXPORTS:
        from backend.services.strategy import runtime as _runtime

        return getattr(_runtime, name)
    if name in _LAZY_INTERNAL_ROUTE_EXPORTS:
        from backend.services.strategy.internal_routes import create_pi_internal_router

        return create_pi_internal_router
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(__all__)
