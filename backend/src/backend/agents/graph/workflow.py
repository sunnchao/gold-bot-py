"""Pure Python workflow assembly & invocation (Spec §2.1)。

原 StateGraph 替换为轻量级 SimpleWorkflow（保留条件路由语义）。
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from backend.agents.graph.edges import route_after_arbitration, route_after_fetch
from backend.agents.graph.state import AnalysisGraphState
from backend.agents.graph.workflow_nodes import WorkflowNodes


class SimpleWorkflow:
    """轻量级状态机，替代 LangGraph StateGraph（无外部依赖）。"""

    def __init__(self) -> None:
        self._nodes: dict[str, Callable[[Any], Awaitable[dict[str, Any]]]] = {}
        self._edges: dict[str, str] = {}
        self._conditional_edges: dict[str, tuple[Callable[[Any], str], dict[str, str]]] = {}

    def add_node(self, name: str, func: Callable[[Any], Awaitable[dict[str, Any]]]) -> SimpleWorkflow:
        self._nodes[name] = func
        return self

    def add_edge(self, from_node: str, to_node: str) -> SimpleWorkflow:
        self._edges[from_node] = to_node
        return self

    def add_conditional_edges(
        self,
        from_node: str,
        router: Callable[[Any], str],
        edges: dict[str, str],
    ) -> SimpleWorkflow:
        self._conditional_edges[from_node] = (router, edges)
        return self

    def compile(self):
        return self

    async def ainvoke(self, initial_state: dict) -> dict:
        state = initial_state.copy()
        current = "__start__"

        while current != "__end__":
            if current == "__start__":
                current = self._edges.get("__start__", "__end__")
                continue

            if current not in self._nodes:
                break

            node_func = self._nodes[current]
            updated = await node_func(state)
            state.update(updated)

            if current in self._conditional_edges:
                router, edge_map = self._conditional_edges[current]
                route_key = router(state)
                current = edge_map.get(route_key, "__end__")
            elif current in self._edges:
                current = self._edges[current]
            else:
                current = "__end__"

        return state


def _monotonic_ms() -> int:
    return int(time.monotonic() * 1000)


def _now_iso() -> str:
    return (
        datetime.now(UTC)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


class WorkflowService:
    """Compiles and runs the analysis StateGraph."""

    def __init__(self, nodes: WorkflowNodes) -> None:
        self._nodes = nodes
        self._compiled_workflow: Any | None = None

    def _build_workflow(self) -> Any:
        nodes = self._nodes
        graph = (
            SimpleWorkflow()
            .add_node("fetchData", nodes.fetch_data)
            .add_node("dispatchAnalysis", nodes.dispatch_analysis)
            .add_node("runComprehensiveAnalysis", nodes.comprehensive_analysis)
            .add_node("composeSignal", nodes.compose_signal)
            .add_node("publishResult", nodes.publish_result)
            .add_node("skipNode", nodes.skip_node)
            .add_node("errorNode", nodes.error_node)
            .add_edge("__start__", "fetchData")
            .add_conditional_edges(
                "fetchData",
                self._route_after_fetch,
                {"error": "errorNode", "skip": "skipNode", "analyze": "dispatchAnalysis"},
            )
            .add_edge("dispatchAnalysis", "runComprehensiveAnalysis")
            .add_edge("runComprehensiveAnalysis", "composeSignal")
            .add_conditional_edges(
                "composeSignal",
                self._route_after_arbitration,
                {"publish": "publishResult", "skip_publish": "__end__"},
            )
            .add_edge("publishResult", "__end__")
            .add_edge("skipNode", "__end__")
            .add_edge("errorNode", "__end__")
        )
        return graph.compile()

    @staticmethod
    def _route_after_fetch(state: AnalysisGraphState) -> str:
        return route_after_fetch(state)

    @staticmethod
    def _route_after_arbitration(state: AnalysisGraphState) -> str:
        return route_after_arbitration(state)

    def _get_workflow(self) -> Any:
        if self._compiled_workflow is None:
            self._compiled_workflow = self._build_workflow()
        return self._compiled_workflow

    async def run(
        self,
        account_id: str,
        symbols_or_symbol: str | list[str],
        initial_state: dict[str, Any] | None = None,
    ) -> AnalysisGraphState:
        """Run the workflow for one or more symbols; appends wall-clock duration."""
        symbols = symbols_or_symbol if isinstance(symbols_or_symbol, list) else [symbols_or_symbol]
        primary_symbol = symbols[0] if symbols else ""
        start_time = _monotonic_ms()
        initial: dict[str, Any] = {
            "accountId": account_id,
            "symbol": primary_symbol,
            "symbols": symbols,
            "timestamp": _now_iso(),
            "logs": [],
            "errors": [],
        }
        if initial_state:
            initial.update(initial_state)

        result = await self._get_workflow().ainvoke(initial)

        return {
            **result,
            "symbol": result.get("symbol") or primary_symbol,
            "symbols": result.get("symbols") or symbols,
            "duration": _monotonic_ms() - start_time,
        }
