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

    cfg = PiClientConfig(base_url="http://pi-runtime:3000", main_model="qwen4-max")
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


# ── SSE 流式消费、reasoning 拆分与纯空闲读超时 ─────────────────────────────────

def _sse_resp(*events: tuple[str, dict], status: int = 200) -> httpx.Response:
    chunks = "".join(f"event: {name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n" for name, payload in events)
    return httpx.Response(
        status,
        headers={"content-type": "text/event-stream; charset=utf-8"},
        content=chunks.encode("utf-8"),
    )


async def test_sse_stream_separates_reasoning_and_content_and_preserves_invoke_pure_content() -> None:
    """SSE stream: true → PiStreamResult 暴露 reasoning 与纯正文，invoke/invoke_layered 只返回纯正文。"""
    from backend.agents.tools.pi_client import PiClient, PiClientConfig

    seen_bodies: list[dict] = []
    seen_accepts: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen_bodies.append(json.loads(req.content))
        seen_accepts.append(req.headers.get("accept", ""))
        return _sse_resp(
            ("reasoning", {"delta": "step 1 "}),
            ("reasoning", {"delta": "step 2"}),
            ("content", {"delta": "pure "}),
            ("content", {"delta": "body"}),
            ("tool_call", {"active": True}),
            (
                "done",
                {
                    "model": "deepseek-v4.1-flash",
                    "content": "pure body",
                    "reasoning": "step 1 step 2",
                    "stopReason": "toolUse",
                    "toolUse": {"id": "tc1", "name": "patrol_decision", "input": {"action": "HOLD"}},
                    "usage": {"inputTokens": 50, "outputTokens": 20, "cacheReadTokens": 10},
                    "timing": {"firstContentMs": 120, "durationMs": 450},
                },
            ),
        )

    cfg = PiClientConfig(base_url="http://pi-runtime:3000", main_model="deepseek-v4.1-flash")
    client = PiClient(cfg, transport=httpx.MockTransport(handler))
    try:
        streamed = await client.stream_layered(["sys"], ["user"])
        invoked = await client.invoke_layered(["sys"], ["user"])
    finally:
        await client.close()

    assert all(body.get("stream") is True for body in seen_bodies)
    assert all("text/event-stream" in header for header in seen_accepts)
    assert streamed.content == "pure body"
    assert streamed["content"] == "pure body"
    assert streamed.reasoning == "step 1 step 2"
    assert streamed["reasoning"] == "step 1 step 2"
    assert streamed.tool_use is not None and streamed.tool_use.name == "patrol_decision"
    assert invoked == "pure body"


async def test_sse_error_event_504_raises_aborted_without_fallback() -> None:
    """SSE event: error (status=504) → 抛 PiAbortedError 且不触发主/备回退。"""
    from backend.agents.tools.pi_client import PiAbortedError, PiClient, PiClientConfig

    models_tried: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        models_tried.append(json.loads(req.content)["model"])
        return _sse_resp(
            ("content", {"delta": "partial"}),
            ("error", {"status": 504, "error": "deadline_exceeded", "stopReason": "aborted"}),
        )

    cfg = PiClientConfig(
        base_url="http://pi-runtime:3000",
        main_model="deepseek-v4.1-flash",
        fallback_model="qwen4-max",
    )
    client = PiClient(cfg, transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(PiAbortedError):
            await client.stream_layered([], ["analyze"])
    finally:
        await client.close()

    assert models_tried == ["deepseek-v4.1-flash"]


async def test_sse_truncated_stream_without_done_raises_and_never_returns_partial() -> None:
    """SSE 中途断流（缺少 done 事件）→ 抛 PiStopReasonError，绝不返回残缺内容。"""
    from backend.agents.tools.pi_client import PiClient, PiClientConfig, PiStopReasonError

    def handler(_req: httpx.Request) -> httpx.Response:
        return _sse_resp(
            ("reasoning", {"delta": "thinking"}),
            ("content", {"delta": "half answer"}),
        )

    cfg = PiClientConfig(base_url="http://pi-runtime:3000", main_model="deepseek-v4.1-flash")
    client = PiClient(cfg, transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(PiStopReasonError, match="without done"):
            await client.stream_layered([], ["analyze"])
    finally:
        await client.close()


async def test_sse_error_event_502_triggers_fallback_when_distinct_model_configured() -> None:
    """SSE event: error (status=502) → 主模型失败且存在异构 fallback 时回退一次。"""
    from backend.agents.tools.pi_client import PiClient, PiClientConfig

    models_tried: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        model = json.loads(req.content)["model"]
        models_tried.append(model)
        if model == "deepseek-v4.1-flash":
            return _sse_resp(("error", {"status": 502, "error": "upstream_completion_failed", "stopReason": "error"}))
        return _sse_resp(("done", {"model": model, "content": "recovered", "reasoning": "", "stopReason": "stop"}))

    cfg = PiClientConfig(
        base_url="http://pi-runtime:3000",
        main_model="deepseek-v4.1-flash",
        fallback_model="qwen4-max",
    )
    client = PiClient(cfg, transport=httpx.MockTransport(handler))
    try:
        out = await client.invoke_layered([], ["analyze"])
    finally:
        await client.close()

    assert models_tried == ["deepseek-v4.1-flash", "qwen4-max"]
    assert out == "recovered"


async def test_sse_per_frame_read_timeout_allows_long_active_stream_and_aborts_on_stall() -> None:
    """真实 loopback TCP 验证：活跃 SSE 总时长超 read_timeout 不超时；静默超 read_timeout 抛 PiAbortedError。"""
    import asyncio

    from backend.agents.tools.pi_client import PiAbortedError, PiClient, PiClientConfig

    mode = {"stall": False}

    async def handle_conn(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            # Consume HTTP headers + body
            header_bytes = await reader.readuntil(b"\r\n\r\n")
            content_length = 0
            for line in header_bytes.decode("latin-1").split("\r\n"):
                if line.lower().startswith("content-length:"):
                    content_length = int(line.split(":", 1)[1].strip())
            if content_length > 0:
                await reader.readexactly(content_length)

            writer.write(
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: text/event-stream; charset=utf-8\r\n"
                b"Cache-Control: no-cache\r\n"
                b"Connection: close\r\n\r\n"
            )
            await writer.drain()

            if mode["stall"]:
                writer.write(b'event: reasoning\ndata: {"delta":"start"}\n\n')
                await writer.drain()
                await asyncio.sleep(0.45)
            else:
                # 5 frames spaced 70ms apart → total 350ms >> read_timeout (180ms)
                for idx in range(5):
                    await asyncio.sleep(0.07)
                    evt = f'event: content\ndata: {json.dumps({"delta": f"c{idx}"})}\n\n'.encode()
                    writer.write(evt)
                    await writer.drain()
                done = {
                    "model": "deepseek-v4.1-flash",
                    "content": "c0c1c2c3c4",
                    "reasoning": "",
                    "stopReason": "stop",
                    "usage": {"inputTokens": 10, "outputTokens": 5},
                }
                writer.write(f"event: done\ndata: {json.dumps(done)}\n\n".encode())
                await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(handle_conn, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    client = PiClient(
        PiClientConfig(
            base_url=f"http://127.0.0.1:{port}",
            main_model="deepseek-v4.1-flash",
            fallback_model="qwen4-max",
            read_timeout_seconds=0.18,
        )
    )
    try:
        # Active long stream succeeds despite total duration > read_timeout_seconds
        res = await client.stream_layered([], ["active"])
        assert res.content == "c0c1c2c3c4"

        # Silent stall > read_timeout_seconds raises PiAbortedError
        mode["stall"] = True
        with pytest.raises(PiAbortedError):
            await client.stream_layered([], ["stall"])
    finally:
        await client.close()
        server.close()
        await server.wait_closed()


def test_dual_layer_runtime_aligns_idle_read_timeout_and_removes_hard_strategic_cap() -> None:
    """create_dual_layer_runtime 对齐 65s 逐帧读超时（60s+5s），未设 PI_STRATEGIC_TIMEOUT_MS 时不强加总时长截断。"""
    from unittest.mock import MagicMock

    from backend.services.strategy.runtime import create_dual_layer_runtime

    rt_default = create_dual_layer_runtime(store=MagicMock(), env={})
    assert rt_default.fast_pi_client._complete_timeout.read == 65.0
    assert rt_default.strategic_pi_client._complete_timeout.read == 65.0
    assert rt_default.strategic_pi_client._strategic_timeout.read is None

    rt_custom = create_dual_layer_runtime(
        store=MagicMock(),
        env={"PI_IDLE_TIMEOUT_MS": "90000", "PI_STRATEGIC_TIMEOUT_MS": "600000"},
    )
    assert rt_custom.fast_pi_client._complete_timeout.read == 95.0
    assert rt_custom.strategic_pi_client._strategic_timeout.read == 600.0


async def test_pi_client_responses_complete_and_structured_output_passthrough() -> None:
    """PiClient.responses_complete 支持 Responses 原生 instructions/input/text.format。"""
    from backend.agents.tools.pi_client import (
        PiClient,
        PiClientConfig,
        build_json_schema_text_format,
    )

    seen: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(json.loads(req.content))
        return _json_resp(
            {
                "content": '{"bias":"bullish","confidence":88}',
                "stopReason": "stop",
                "usage": {
                    "input_tokens": 120,
                    "output_tokens": 20,
                    "input_tokens_details": {"cached_tokens": 80},
                },
            }
        )

    client = PiClient(
        PiClientConfig(base_url="http://pi-runtime:3000", main_model="deepseek-v4.1-flash"),
        transport=httpx.MockTransport(handler),
    )
    fmt = build_json_schema_text_format(
        "demo_schema",
        {
            "type": "object",
            "additionalProperties": False,
            "required": ["bias", "confidence"],
            "properties": {"bias": {"type": "string"}, "confidence": {"type": "integer"}},
        },
    )
    try:
        res = await client.responses_complete(
            instructions="Return JSON.",
            input_items=[{"role": "user", "content": [{"type": "input_text", "text": "Analyze XAUUSD"}]}],
            opts={"text": fmt, "max_output_tokens": 1024, "reasoning": {"effort": "none"}},
        )
    finally:
        await client.close()

    assert res.content == '{"bias":"bullish","confidence":88}'
    assert res.cache_stats.input_tokens == 120
    assert res.cache_stats.read_tokens == 80
    body = seen[0]
    assert "messages" not in body
    assert body["instructions"] == "Return JSON."
    assert body["input"][0]["content"][0]["type"] == "input_text"
    assert body["text"]["format"]["type"] == "json_schema"
    assert body["text"]["format"]["name"] == "demo_schema"
    assert body["max_output_tokens"] == 1024
    assert body["reasoning"] == {"effort": "none"}


async def test_specialists_attach_responses_json_schema_text_format() -> None:
    """三大专员调用 PiClient 时均透传 Responses 原生 text.format (json_schema)。"""
    from backend.agents.agents.risk_manager import RiskManagerService
    from backend.agents.agents.sr_analyst import SrAnalystService
    from backend.agents.agents.technical_analyst import TechnicalAnalystService
    from backend.agents.tools.pi_client import PiClient, PiClientConfig

    seen: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        seen.append(body)
        schema_name = ((body.get("text") or {}).get("format") or {}).get("name")
        if schema_name == "technical_analysis":
            content = json.dumps(
                {
                    "bias": "bullish",
                    "confidence": 75,
                    "phase": "trending",
                    "indicators_summary": "偏多 (Bullish)",
                    "support_levels": [],
                    "resistance_levels": [],
                    "recommendation": "hold",
                    "rationale": "趋势延续 (Trend)",
                }
            )
        elif schema_name == "sr_analysis":
            content = json.dumps(
                {
                    "support_levels": [],
                    "resistance_levels": [],
                    "recommendation": "观望 (Hold)",
                    "rationale": "区间内 (In range)",
                }
            )
        else:
            content = json.dumps(
                {
                    "riskLevel": "medium",
                    "maxPositionSize": 0.1,
                    "suggestedSL": 3680.0,
                    "suggestedTP": 3760.0,
                    "warnings": ["正常 (Normal)"],
                    "addOn": False,
                }
            )
        return _json_resp({"content": content, "stopReason": "stop", "usage": {"inputTokens": 10, "outputTokens": 10}})

    client = PiClient(
        PiClientConfig(base_url="http://pi-runtime:3000", main_model="deepseek-v4.1-flash"),
        transport=httpx.MockTransport(handler),
    )
    payload = {
        "market": {"symbol": "GOLDM#", "bid": 3730.0, "ask": 3730.5, "spread": 5.0},
        "account": {"balance": 10000.0, "equity": 10000.0, "currency": "USD", "leverage": 100},
        "indicators": {"H1": {"close": 3730.0, "atr": 12.0}, "H4": {"close": 3730.0, "atr": 25.0}},
        "positions": [],
    }
    try:
        await TechnicalAnalystService(client).run(payload, "GOLDM#")
        await SrAnalystService(client).run(payload, "GOLDM#")
        await RiskManagerService(client).run(None, payload, "GOLDM#")
    finally:
        await client.close()

    names = [((b.get("text") or {}).get("format") or {}).get("name") for b in seen]
    assert names == ["technical_analysis", "sr_analysis", "risk_assessment"]
    for b in seen:
        assert b["text"]["format"]["type"] == "json_schema"
        assert b["text"]["format"]["strict"] is True


def test_dual_layer_runtime_resolves_fast_and_strategic_models() -> None:
    """优先读 PI_FAST_MODEL 并回落至 LLM_TRADE_MODEL/LLM_SPECIALIST_MODEL，战略层保持 qwen4-max。"""
    from unittest.mock import MagicMock

    from backend.services.strategy.runtime import create_dual_layer_runtime

    rt_default = create_dual_layer_runtime(store=MagicMock(), env={})
    assert rt_default.strategic_pi_client.get_model() == "qwen4-max"
    assert rt_default.fast_pi_client.get_model() == "deepseek-v4.1-flash"

    rt_trade_fallback = create_dual_layer_runtime(
        store=MagicMock(),
        env={"LLM_TRADE_MODEL": "deepseek-v4.1-flash-1214"},
    )
    assert rt_trade_fallback.strategic_pi_client.get_model() == "qwen4-max"
    assert rt_trade_fallback.fast_pi_client.get_model() == "deepseek-v4.1-flash-1214"

    rt_pi_fast = create_dual_layer_runtime(
        store=MagicMock(),
        env={
            "PI_FAST_MODEL": "deepseek-v4.1-flash-1214",
            "LLM_TRADE_MODEL": "deepseek-v4.1-flash",
            "LLM_SPECIALIST_MODEL": "deepseek-v4.1-flash",
            "LLM_FALLBACK_MODEL": "deepseek-v4.1-flash",
        },
    )
    assert rt_pi_fast.strategic_pi_client.get_model() == "qwen4-max"
    assert rt_pi_fast.strategic_pi_client._config.fallback_model == "deepseek-v4.1-flash"
    assert rt_pi_fast.fast_pi_client.get_model() == "deepseek-v4.1-flash-1214"
    assert rt_pi_fast.fast_pi_client._config.thinking_disabled is True
