"""Phase 0 验收：PiClient 协议实现（Spec §2.1）

验收标准：
- backend.agents.tools.pi_client.PiClient 实现 LlmClient 协议
  （stream_layered / invoke_layered / stream_invoke / invoke）
- 新增 run_strategic_agent() 对接 /v1/agent/strategic
- invoke_layered → POST /v1/complete
- run_strategic_agent → POST /v1/agent/strategic
- stopReason=error → 抛异常，不返回半截内容
- stopReason=aborted → 抛异常且不触发主/备切换
- 主模型 HTTP 错误 → PiClient 自动切换 fallback_model 重试
- 源文件不导入 langchain / langgraph

当前状态：backend/agents/tools/pi_client.py 尚不存在 — 所有测试均 FAIL，
直到 Phase 0 实现完成。
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import httpx
import pytest

# ── 辅助函数 ──────────────────────────────────────────────────────────────────

def _json_resp(body: dict, status: int = 200) -> httpx.Response:
    return httpx.Response(status, json=body)


def _complete_ok(content: str = "analysis result") -> dict:
    return {"content": content, "stopReason": "end_turn", "usage": {"inputTokens": 10, "outputTokens": 5}}


def _complete_err() -> dict:
    return {"content": None, "stopReason": "error", "usage": {"inputTokens": 10, "outputTokens": 0}}


def _complete_aborted() -> dict:
    return {"content": None, "stopReason": "aborted", "usage": {"inputTokens": 10, "outputTokens": 0}}


# ── import guard ──────────────────────────────────────────────────────────────

def test_pi_client_module_exists() -> None:
    """PiClient 模块必须存在，否则 Phase 0 未实现。"""
    spec = importlib.util.find_spec("backend.agents.tools.pi_client")
    assert spec is not None, "backend/agents/tools/pi_client.py 尚不存在，请完成 Phase 0 实现"


def test_pi_client_does_not_import_langchain() -> None:
    """源文件禁止导入 langchain / langgraph（Spec §2.1 前置铁律）。"""
    spec = importlib.util.find_spec("backend.agents.tools.pi_client")
    assert spec is not None, "pi_client 模块不存在，跳过源码检查"
    source = Path(spec.origin).read_text()
    assert "langchain" not in source, "pi_client.py 不得导入 langchain"
    assert "langgraph" not in source, "pi_client.py 不得导入 langgraph"


# ── 协议方法存在性 ────────────────────────────────────────────────────────────

def test_pi_client_implements_llm_client_protocol() -> None:
    """PiClient 必须实现 stream_layered / invoke_layered / stream_invoke / invoke。"""
    from backend.agents.tools.pi_client import PiClient  # type: ignore[import]

    for method in ("stream_layered", "invoke_layered", "stream_invoke", "invoke", "run_strategic_agent"):
        assert hasattr(PiClient, method), f"PiClient 缺少方法 {method}"


# ── /v1/complete 路由 ─────────────────────────────────────────────────────────

async def test_invoke_layered_posts_to_v1_complete() -> None:
    """invoke_layered 必须向 /v1/complete 发 POST 请求。"""
    from backend.agents.tools.pi_client import PiClient, PiClientConfig  # type: ignore[import]

    captured: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        captured.append(req)
        return _json_resp(_complete_ok())

    cfg = PiClientConfig(base_url="http://pi-runtime:3000", main_model="deepseek-v4.1-flash")
    client = PiClient(cfg, transport=httpx.MockTransport(handler))
    result = await client.invoke_layered([], [])

    assert len(captured) == 1
    assert captured[0].url.path == "/v1/complete"
    assert captured[0].method == "POST"
    assert result == "analysis result"


# ── /v1/agent/strategic 路由 ──────────────────────────────────────────────────

async def test_run_strategic_agent_posts_to_v1_agent_strategic() -> None:
    """run_strategic_agent 必须向 /v1/agent/strategic 发 POST 请求。"""
    from backend.agents.tools.pi_client import PiClient, PiClientConfig  # type: ignore[import]

    captured: list[httpx.Request] = []
    plan_payload = {"bias": "buy", "confidence": 80, "entry_zone_low": 2990.0, "entry_zone_high": 3010.0}

    def handler(req: httpx.Request) -> httpx.Response:
        captured.append(req)
        return _json_resp({"plan": plan_payload, "terminate": True})

    cfg = PiClientConfig(base_url="http://pi-runtime:3000", main_model="kimi-k3.1-pro")
    client = PiClient(cfg, transport=httpx.MockTransport(handler))
    result = await client.run_strategic_agent({"symbol": "XAUUSD", "account_id": "acc-1"})

    assert captured[0].url.path == "/v1/agent/strategic"
    assert result["terminate"] is True
    assert result["plan"]["bias"] == "buy"


# ── stopReason 语义 ───────────────────────────────────────────────────────────

async def test_stop_reason_error_raises_and_does_not_return_content() -> None:
    """stopReason=error → 必须抛出异常，不得返回半截内容（Spec §2.1）。"""
    from backend.agents.tools.pi_client import PiClient, PiClientConfig  # type: ignore[import]

    def handler(_req: httpx.Request) -> httpx.Response:
        return _json_resp(_complete_err())

    cfg = PiClientConfig(base_url="http://pi-runtime:3000", main_model="deepseek-v4.1-flash")
    client = PiClient(cfg, transport=httpx.MockTransport(handler))

    with pytest.raises(Exception, match="error"):
        await client.invoke_layered([], [])


@pytest.mark.parametrize(
    ("status", "payload"),
    [
        (200, _complete_aborted()),
        (502, _complete_aborted()),
        (504, {"error": "deadline_exceeded"}),
    ],
    ids=["success-with-abort", "error-with-abort", "runtime-deadline"],
)
async def test_stop_reason_aborted_raises_without_fallback(status: int, payload: dict) -> None:
    """运行时中止（包括非 2xx）不触发主备切换（Spec §2.1）。"""
    from backend.agents.tools.pi_client import PiAbortedError, PiClient, PiClientConfig

    models: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        models.append(json.loads(req.content)["model"])
        if len(models) > 1:
            return _json_resp(_complete_ok("unexpected fallback"))
        return _json_resp(payload, status)

    cfg = PiClientConfig(
        base_url="http://pi-runtime:3000",
        main_model="deepseek-v4.1-flash",
        fallback_model="deepseek-v4.1-pro",
    )
    client = PiClient(cfg, transport=httpx.MockTransport(handler))

    try:
        with pytest.raises(PiAbortedError):
            await client.invoke_layered([], ["Review closed bars"])
    finally:
        await client.close()

    assert models == [cfg.main_model], "aborted 不得触发 fallback 重试（应只请求一次）"


# ── 主/备模型回退 ─────────────────────────────────────────────────────────────

async def test_main_model_error_triggers_fallback() -> None:
    """主模型 HTTP 500 → PiClient 自动切换 fallback_model 重试（Spec §2.1）。"""
    from backend.agents.tools.pi_client import PiClient, PiClientConfig  # type: ignore[import]

    requests_seen: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        requests_seen.append(body)
        if body.get("model") == "deepseek-v4.1-flash":
            return httpx.Response(500, json={"error": "server error"})
        return _json_resp(_complete_ok("fallback ok"))

    cfg = PiClientConfig(
        base_url="http://pi-runtime:3000",
        main_model="deepseek-v4.1-flash",
        fallback_model="deepseek-v4.1-pro",
    )
    client = PiClient(cfg, transport=httpx.MockTransport(handler))
    result = await client.invoke_layered([], [])

    models_tried = [r.get("model") for r in requests_seen]
    assert "deepseek-v4.1-flash" in models_tried, "主模型必须先被尝试"
    assert "deepseek-v4.1-pro" in models_tried, "主模型失败后必须切换到 fallback_model"
    assert result == "fallback ok"
