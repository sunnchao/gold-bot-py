"""Pi Runtime 战略层内网回调路由（Spec §2.1 & §4）。

对接 `pi-runtime/src/strategic.mjs` 发起的 7 个内网只读与提交端点：
- POST /_internal/pi/market-context
- POST /_internal/pi/memory
- POST /_internal/pi/live-state
- POST /_internal/pi/specialists/technical
- POST /_internal/pi/specialists/sr
- POST /_internal/pi/specialists/risk
- POST /_internal/pi/submit-strategy-plan
"""

from __future__ import annotations

import hmac
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from backend.agents.tools.pi_client import PiClient
from backend.agents.tools.specialists import (
    run_risk_specialist,
    run_sr_specialist,
    run_technical_specialist,
)
from backend.services.strategy.service import StrategicReviewService

__all__ = ["create_pi_internal_router"]


def create_pi_internal_router(
    *,
    strategic_service: StrategicReviewService,
    specialist_client: PiClient,
    shared_secret: str,
) -> APIRouter:
    """构建带共享密钥鉴权的 `/_internal/pi/*` FastAPI 路由。"""
    router = APIRouter(prefix="/_internal/pi", include_in_schema=False)
    expected_secret = shared_secret.strip()

    async def _parse_and_auth(request: Request) -> tuple[dict[str, Any] | None, JSONResponse | None]:
        provided = (request.headers.get("x-pi-runtime-secret") or "").strip()
        if not expected_secret or not hmac.compare_digest(provided, expected_secret):
            return None, JSONResponse(status_code=401, content={"error": "unauthorized"})
        try:
            body = await request.json()
        except ValueError:
            return None, JSONResponse(status_code=400, content={"error": "invalid_json"})
        if not isinstance(body, dict):
            return None, JSONResponse(status_code=400, content={"error": "invalid_payload"})
        return body, None

    async def _get_ctx(body: dict[str, Any]):
        return await strategic_service.resolve_context(
            run_id=str(body.get("run_id") or "") or None,
            account_id=str(body.get("account_id") or ""),
            symbol=str(body.get("symbol") or ""),
            timeframe=str(body.get("timeframe") or "H1"),
            bar_time=body.get("bar_time") or 0,
        )

    @router.post("/market-context")
    async def market_context(request: Request) -> JSONResponse:
        body, err = await _parse_and_auth(request)
        if err is not None or body is None:
            return err or JSONResponse(status_code=400, content={"error": "invalid"})
        ctx = await _get_ctx(body)
        return JSONResponse(status_code=200, content=ctx.market_context)

    @router.post("/memory")
    async def memory(request: Request) -> JSONResponse:
        body, err = await _parse_and_auth(request)
        if err is not None or body is None:
            return err or JSONResponse(status_code=400, content={"error": "invalid"})
        ctx = await _get_ctx(body)
        return JSONResponse(
            status_code=200,
            content={"logs": ctx.memory_logs, "formatted": ctx.memory_prompt},
        )

    @router.post("/live-state")
    async def live_state(request: Request) -> JSONResponse:
        body, err = await _parse_and_auth(request)
        if err is not None or body is None:
            return err or JSONResponse(status_code=400, content={"error": "invalid"})
        ctx = await _get_ctx(body)
        return JSONResponse(status_code=200, content=ctx.live_state)

    @router.post("/specialists/technical")
    async def specialist_technical(request: Request) -> JSONResponse:
        body, err = await _parse_and_auth(request)
        if err is not None or body is None:
            return err or JSONResponse(status_code=400, content={"error": "invalid"})
        ctx = await _get_ctx(body)
        res = await run_technical_specialist(specialist_client, ctx.specialist_payload, ctx.symbol)
        return JSONResponse(status_code=200, content=res)

    @router.post("/specialists/sr")
    async def specialist_sr(request: Request) -> JSONResponse:
        body, err = await _parse_and_auth(request)
        if err is not None or body is None:
            return err or JSONResponse(status_code=400, content={"error": "invalid"})
        ctx = await _get_ctx(body)
        res = await run_sr_specialist(specialist_client, ctx.specialist_payload, ctx.symbol)
        return JSONResponse(status_code=200, content=res)

    @router.post("/specialists/risk")
    async def specialist_risk(request: Request) -> JSONResponse:
        body, err = await _parse_and_auth(request)
        if err is not None or body is None:
            return err or JSONResponse(status_code=400, content={"error": "invalid"})
        ctx = await _get_ctx(body)
        tech_summary = {
            "symbol": ctx.symbol,
            "timeframe": ctx.timeframe,
            "indicators": (ctx.market_context or {}).get("indicators", {}),
            "wave": (ctx.market_context or {}).get("wave", {}),
            "market_regime": (ctx.live_state or {}).get("market_regime", {}),
            "economic_events": (ctx.live_state or {}).get("economic_events", {}),
        }
        res = await run_risk_specialist(specialist_client, tech_summary, ctx.specialist_payload, ctx.symbol)
        return JSONResponse(status_code=200, content=res)

    @router.post("/strategy-tools/{tool_name}")
    async def strategy_tool(tool_name: str, request: Request) -> JSONResponse:
        body, err = await _parse_and_auth(request)
        if err is not None or body is None:
            return err or JSONResponse(status_code=400, content={"error": "invalid"})
        ctx = await _get_ctx(body)
        raw_input = body.get("input")
        tool_args: dict[str, Any] = raw_input if isinstance(raw_input, dict) else {}
        res = await strategic_service.execute_strategy_tool(ctx, tool_name, tool_args)
        return JSONResponse(status_code=200, content=res)

    @router.post("/submit-strategy-plan")
    async def submit_strategy_plan(request: Request) -> JSONResponse:
        body, err = await _parse_and_auth(request)
        if err is not None or body is None:
            return err or JSONResponse(status_code=400, content={"error": "invalid"})
        raw_input = body.get("input")
        proposal: dict[str, Any] = raw_input if isinstance(raw_input, dict) else {}
        verdict = await strategic_service.validate_submission(
            run_id=str(body.get("run_id") or "") or None,
            account_id=str(body.get("account_id") or ""),
            symbol=str(body.get("symbol") or ""),
            proposal=proposal,
        )
        status_code = 200 if verdict.get("passed") else 422
        return JSONResponse(status_code=status_code, content=verdict)

    return router
