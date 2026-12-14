import os
from typing import Literal

import uvicorn
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from backend.agents.runtime import create_agent_workflow
from backend.api.app import create_api_app
from backend.core.config import load_gold_bot_env
from backend.core.database import create_store_from_env, ensure_store_schema
from backend.notifications import FeishuNotifier
from backend.services.strategy.runtime import DualLayerRuntime, create_dual_layer_runtime


class HealthResponse(BaseModel):
    status: Literal["ok"]
    service: str


runtime_env = load_gold_bot_env()
store = create_store_from_env(runtime_env)
agent_env = dict(os.environ)
agent_token = (agent_env.get("GOLDBOT_API_TOKEN") or runtime_env.GB_ADMIN_TOKEN).strip()
if agent_token:
    agent_env["GOLDBOT_API_TOKEN"] = agent_token
if runtime_env.GB_REDIS_URL and "GB_REDIS_URL" not in agent_env:
    agent_env["GB_REDIS_URL"] = runtime_env.GB_REDIS_URL

feishu_notifier = FeishuNotifier(
    webhook_url=runtime_env.GB_FEISHU_WEBHOOK_URL,
    secret=runtime_env.GB_FEISHU_SECRET,
    log=print,
)
architecture_mode = (
    agent_env.get("GB_AI_ARCHITECTURE_MODE", "dual_layer").strip().lower() or "dual_layer"
)

dual_runtime: DualLayerRuntime | None = None
app_options: dict[str, object] = {
    "store": store,
    "feishu": feishu_notifier,
    "ai_architecture_mode": architecture_mode,
}

if architecture_mode == "dual_layer":
    dual_runtime = create_dual_layer_runtime(
        store=store,
        env=agent_env,
        feishu=feishu_notifier,
    )
    app_options.update(
        {
            "bar_close_events": dual_runtime.router,
            "internal_router": dual_runtime.internal_router,
            "on_positions_saved": dual_runtime.on_positions_saved,
            "on_trades_saved": dual_runtime.on_trades_saved,
        }
    )
else:
    agent_workflow = create_agent_workflow(agent_env)

    async def trigger_llm_analysis(
        account_id: str, symbol: str, timeframe: str, bar_time: str
    ) -> None:
        await agent_workflow.run(
            account_id,
            [symbol],
            {"triggerTimeframe": timeframe, "barCloseTime": bar_time},
        )

    app_options["llm_analysis_trigger"] = trigger_llm_analysis

if agent_token:
    app_options.update(
        {
            "valid_tokens": {agent_token},
            "token_accounts": {agent_token: set()},
            "admin_tokens": {agent_token},
        }
    )

app = create_api_app(app_options)
if dual_runtime is not None:
    dual_runtime.bind_app(app)


@app.on_event("startup")
async def initialize_persistence() -> None:
    await ensure_store_schema(store)
    if dual_runtime is not None:
        await dual_runtime.startup()


@app.on_event("shutdown")
async def shutdown_runtime() -> None:
    if dual_runtime is not None:
        await dual_runtime.shutdown()
    await store.close()


app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/health", response_model=HealthResponse, tags=["system"])
async def health() -> HealthResponse:
    return HealthResponse(status="ok", service="backend")


def run() -> None:
    uvicorn.run("backend.main:app", host="0.0.0.0", port=8000, reload=True)
