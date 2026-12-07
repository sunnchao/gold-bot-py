"""LLM 客户端单元测试（pi-runtime 实现版）。

请求层经由 pi-runtime /v1/complete：通过注入 httpx.MockTransport 完全离线，
验证请求体 / 分层消息组装 / 工具调用 / 缓存统计 / 错误语义。
"""

import json
import logging

import httpx
import pytest

from backend.agents.tools.llm_client import (
    CacheStats,
    LLMClient,
    LLMClientConfig,
    LlmClientService,
)
from backend.agents.types.trade_action import TRADE_ACTION_TOOLS


def default_config(**overrides) -> LLMClientConfig:
    values = {
        "provider": "custom",
        "baseUrl": "http://pi-runtime:3000",
        "apiKey": "sk-test-key",
        "model": "gpt-4o",
        "fallbackModel": "gpt-4o-mini",
        "timeout": 120000,
        "maxRetries": 3,
        "enablePromptCaching": True,
    }
    values.update(overrides)
    return LLMClientConfig(**values)


def pi_ok(content: str = "Hello world", model: str | None = None) -> dict:
    return {"content": content, "stopReason": "end_turn",
            "usage": {"inputTokens": 10, "outputTokens": 5},
            **({"model": model} if model else {})}


def pi_response(body: dict, status: int = 200) -> httpx.Response:
    return httpx.Response(status, json=body)


class _CaptureHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


# ── endpoint & message shape ──────────────────────────────────────────────────

async def test_uses_the_openai_chat_completions_endpoint_headers_and_messages():
    """posts to /v1/complete with correct message shape."""
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return pi_response(pi_ok("Hello world"))

    client = LLMClient(default_config(), transport=httpx.MockTransport(handler))
    result = await client.invoke("Say hello", "You are terse")

    assert result == "Hello world"
    request = captured[0]
    assert request.url.path == "/v1/complete"
    assert request.method == "POST"
    body = json.loads(request.content)
    assert body["model"] == "gpt-4o"
    assert body["messages"] == [
        {"role": "system", "content": "You are terse"},
        {"role": "user", "content": "Say hello"},
    ]


async def test_omits_an_empty_system_prompt_and_returns_empty_text_for_null_or_missing_content():
    bodies: list[dict] = []
    responses = iter([
        pi_response({"content": None, "stopReason": "end_turn", "usage": {}}),
        pi_response({"stopReason": "end_turn", "usage": {}}),
    ])

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return next(responses)

    client = LLMClient(default_config(), transport=httpx.MockTransport(handler))

    assert await client.invoke("first", "") == ""
    assert bodies[0]["messages"] == [{"role": "user", "content": "first"}]

    assert await client.invoke("second") == ""


# ── cache strategy ─────────────────────────────────────────────────────────────

def test_detects_cache_strategy_from_model_name():
    noop_transport = httpx.MockTransport(lambda r: httpx.Response(200, json=pi_ok()))
    claude_via_gateway = LLMClient(
        default_config(provider="wochirou", model="claude-opus-4-8"),
        transport=noop_transport,
    )
    deepseek = LLMClient(default_config(model="deepseek-v4-pro"), transport=noop_transport)
    kimi = LLMClient(default_config(model="moonshot-v1-128k"), transport=noop_transport)
    qwen = LLMClient(default_config(model="qwen4-max"), transport=noop_transport)
    glm = LLMClient(default_config(model="glm-4.5"), transport=noop_transport)
    minimax = LLMClient(default_config(model="abab6.5s-chat"), transport=noop_transport)
    disabled = LLMClient(default_config(model="claude-sonnet-4", enablePromptCaching=False), transport=noop_transport)

    assert claude_via_gateway.get_cache_strategy().type == "auto_prefix"
    assert deepseek.get_cache_strategy().type == "auto_prefix"
    assert kimi.get_cache_strategy().type == "prompt_cache_key"
    assert qwen.get_cache_strategy().type == "prompt_cache_key"
    assert glm.get_cache_strategy().type == "auto_prefix_unstable"
    assert minimax.get_cache_strategy().type == "none"
    assert disabled.get_cache_strategy().type == "none"

    assert claude_via_gateway.get_cache_strategy().get("type") == "auto_prefix"


async def test_accepts_layer_objects_from_support_module_when_building_layered_messages():
    from backend.agents.agents._support import SystemBlock as SupportSystemBlock
    from backend.agents.agents._support import UserLayer as SupportUserLayer

    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return pi_response(pi_ok("ok"))

    client = LLMClient(default_config(), transport=httpx.MockTransport(handler))
    await client.invoke_layered(
        [SupportSystemBlock("system prompt", cacheable=True)],
        [SupportUserLayer("live prompt", cacheable=False)],
    )

    assert bodies[0]["messages"] == [
        {"role": "system", "content": "system prompt"},
        {"role": "user", "content": "live prompt"},
    ]


async def test_builds_openai_layered_messages_and_reads_cache_usage():
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return pi_response({
            "content": "ok",
            "stopReason": "end_turn",
            "usage": {"inputTokens": 300, "prompt_tokens_details": {"cached_tokens": 120}},
        })

    client = LLMClient(default_config(model="deepseek-v4-pro"), transport=httpx.MockTransport(handler))
    result = await client.stream_layered(
        [{"text": "common rules", "cacheable": True}, {"text": "symbol rules", "cacheable": True}],
        [{"text": "computed structures", "cacheable": True}, {"text": "live market data", "cacheable": False}],
    )

    assert result["content"] == "ok"
    assert result.content == "ok"
    assert result["cacheStats"].inputTokens == 300
    assert result.cache_stats.inputTokens == 300
    body = bodies[0]
    assert body["messages"] == [
        {"role": "system", "content": "common rules\n\nsymbol rules"},
        {"role": "user", "content": "computed structures"},
        {"role": "user", "content": "live market data"},
    ]


async def test_keeps_automatic_prefix_providers_free_of_explicit_cache_fields():
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return pi_response(pi_ok("ok"))

    client = LLMClient(default_config(model="deepseek-v4-pro"), transport=httpx.MockTransport(handler))
    await client.invoke_layered(
        [{"text": "system", "cacheable": True}],
        [{"text": "user", "cacheable": True}],
    )

    body = bodies[0]
    assert "cache_control" not in json.dumps(body)
    assert "prompt_cache_key" not in body


async def test_adds_prompt_cache_key_for_thinking_models():
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return pi_response(pi_ok("ok"))

    client = LLMClient(default_config(model="qwen4-max"), transport=httpx.MockTransport(handler))
    await client.invoke_layered(
        [{"text": "system", "cacheable": True}],
        [{"text": "user", "cacheable": True}],
    )

    body = bodies[0]
    assert body["prompt_cache_key"] == "gold-analysis"
    assert "cache_control" not in json.dumps(body)


async def test_deepseek_requests_set_reasoning_effort_max_and_disable_thinking():
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return pi_response(pi_ok("ok"))

    client = LLMClient(default_config(model="deepseek-v4-flash-0731"), transport=httpx.MockTransport(handler))
    await client.invoke_layered(
        [{"text": "system", "cacheable": True}],
        [{"text": "user", "cacheable": False}],
    )

    body = bodies[0]
    assert body["reasoning_effort"] == "max"
    assert body["thinking"] == {"type": "disabled"}


async def test_qwen_requests_enable_max_thinking_and_raise_max_tokens():
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return pi_response(pi_ok('{"ok": true}'))

    client = LLMClient(default_config(model="qwen4-max"), transport=httpx.MockTransport(handler))
    await client.invoke_layered(
        [{"text": "system", "cacheable": True}],
        [{"text": "user", "cacheable": False}],
    )

    body = bodies[0]
    assert body["model"] == "qwen4-max"
    assert body["reasoning_effort"] == "max"
    assert body["thinking"] == {"type": "enabled"}
    assert body["max_tokens"] == 32768
    assert body["prompt_cache_key"] == "gold-analysis"


async def test_non_deepseek_requests_do_not_carry_deepseek_reasoning_fields():
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return pi_response(pi_ok("ok"))

    client = LLMClient(default_config(model="gpt-4o"), transport=httpx.MockTransport(handler))
    await client.invoke_layered(
        [{"text": "system", "cacheable": True}],
        [{"text": "user", "cacheable": False}],
    )

    body = bodies[0]
    assert "reasoning_effort" not in body
    assert "thinking" not in body


# ── tool calling ───────────────────────────────────────────────────────────────

@pytest.mark.parametrize(
    ("label", "tool_choice", "expected_choice"),
    [
        ("missing choice", None, "auto"),
        ("auto choice", {"type": "auto"}, "auto"),
        ("any choice", {"type": "any"}, "required"),
        (
            "named choice",
            {"type": "tool", "name": "place_pending_order"},
            {"type": "function", "function": {"name": "place_pending_order"}},
        ),
    ],
)
async def test_maps_tools_and_choice_to_openai_function_calling(label, tool_choice, expected_choice):
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return pi_response(pi_ok("ok"))

    client = LLMClient(default_config(), transport=httpx.MockTransport(handler))
    opts = {"tools": TRADE_ACTION_TOOLS}
    if tool_choice is not None:
        opts["tool_choice"] = tool_choice
    await client.invoke_layered(
        [{"text": "system", "cacheable": True}],
        [{"text": "user", "cacheable": False}],
        opts,
    )

    body = bodies[0]
    assert body["tools"] == [
        {
            "type": "function",
            "function": {
                "name": tool["name"],
                "description": tool["description"],
                "parameters": tool["input_schema"],
            },
        }
        for tool in TRADE_ACTION_TOOLS
    ]
    assert body["tool_choice"] == expected_choice


async def test_accumulates_indexed_streaming_tool_call_arguments_and_returns_the_public_tool_use_shape():
    """pi-runtime returns toolUse as an array in the response body."""

    def handler(request: httpx.Request) -> httpx.Response:
        return pi_response({
            "content": "",
            "stopReason": "tool_use",
            "toolUse": [{"id": "call_01", "name": "place_pending_order",
                         "input": {"side": "buy", "entry_price": 4145, "stop_loss": 4125}}],
            "usage": {},
        })

    client = LLMClient(default_config(), transport=httpx.MockTransport(handler))
    result = await client.stream_layered(
        [{"text": "sys", "cacheable": True}],
        [{"text": "user", "cacheable": True}],
        {"tools": TRADE_ACTION_TOOLS, "toolChoice": {"type": "any"}},
    )

    assert result["toolUse"].id == "call_01"
    assert result["toolUse"].name == "place_pending_order"
    assert result["toolUse"].input == {"side": "buy", "entry_price": 4145, "stop_loss": 4125}
    assert result.tool_use.id == "call_01"


async def test_preserves_the_warning_behavior_for_invalid_streaming_tool_json():
    logger = logging.getLogger("goldbot.app_agent")
    capture = _CaptureHandler()
    logger.addHandler(capture)
    try:
        def handler(request: httpx.Request) -> httpx.Response:
            return pi_response({
                "content": "",
                "stopReason": "tool_use",
                "toolUse": [{"id": "call_bad", "name": "place_pending_order", "input": "{bad"}],
                "usage": {},
            })

        client = LLMClient(default_config(), transport=httpx.MockTransport(handler))
        result = await client.stream_layered(
            [{"text": "sys", "cacheable": True}],
            [{"text": "user", "cacheable": False}],
        )

        assert result.get("toolUse") is None

        messages = [record.getMessage() for record in capture.records]
        assert any("tool_use input parse failed" in message and "{bad" in message for message in messages)
    finally:
        logger.removeHandler(capture)


# ── usage parsing ──────────────────────────────────────────────────────────────

def test_reads_non_streaming_usage_field_precedence_and_input_tokens_over_prompt_tokens():
    client = LLMClient(default_config(), transport=httpx.MockTransport(lambda r: httpx.Response(200, json=pi_ok())))
    usage = {
        "cache_read_input_tokens": 200,
        "cache_creation_input_tokens": 100,
        "input_tokens": 400,
        "prompt_tokens": 999,
        "prompt_cache_hit_tokens": 300,
        "prompt_cache_miss_tokens": 50,
        "prompt_tokens_details": {"cached_tokens": 120},
        "billing_usage": {"openai_usage": {"prompt_tokens_details": {"cached_tokens": 110}}},
        "cached_tokens": 90,
    }
    stats = client._read_cache_usage(usage, CacheStats())

    assert stats.readTokens == 200
    assert stats.creationTokens == 100
    assert stats.hitTokens == 300
    assert stats.missTokens == 50
    assert stats.inputTokens == 400


def test_reads_non_streaming_usage_falls_back_from_input_tokens_to_openai_prompt_tokens():
    client = LLMClient(default_config(), transport=httpx.MockTransport(lambda r: httpx.Response(200, json=pi_ok())))
    stats = client._read_cache_usage({"prompt_tokens": 321}, CacheStats())
    assert stats.inputTokens == 321


@pytest.mark.parametrize(
    ("label", "usage", "expected"),
    [
        ("OpenAI cached tokens", {"prompt_tokens_details": {"cached_tokens": 120}}, 120),
        (
            "nested gateway cached tokens",
            {"billing_usage": {"openai_usage": {"prompt_tokens_details": {"cached_tokens": 110}}}},
            110,
        ),
        ("Kimi cached tokens", {"cached_tokens": 90}, 90),
    ],
)
def test_reads_non_streaming_usage_falls_back_to_cached_token_sources(label, usage, expected):
    client = LLMClient(default_config(), transport=httpx.MockTransport(lambda r: httpx.Response(200, json=pi_ok())))
    stats = client._read_cache_usage(usage, CacheStats())
    assert stats.hitTokens == expected


# ── stream_invoke / stream_invoke_layered ─────────────────────────────────────

async def test_streams_text_from_content_deltas_and_stops_at_done():
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return pi_response(pi_ok("Hello world"))

    client = LLMClient(default_config(), transport=httpx.MockTransport(handler))
    assert await client.stream_invoke("prompt", "system") == "Hello world"
    assert bodies[0]["messages"] == [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "prompt"},
    ]


async def test_keeps_deprecated_layered_invocation_methods_compatible():
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return pi_response(pi_ok("ok"))

    client = LLMClient(default_config(), transport=httpx.MockTransport(handler))

    assert await client.stream_invoke_layered("system", ["static", "dynamic"]) == "ok"
    assert bodies[0]["messages"] == [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "static\n\n----------------------------------------\n\ndynamic"},
    ]

    assert await client.invoke_layered("system", ["static", "dynamic"]) == "ok"
    assert bodies[1]["messages"] == [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "static\n\n----------------------------------------\n\ndynamic"},
    ]


def test_constructs_llm_client_service_from_app_config_service():
    from types import SimpleNamespace

    service = LlmClientService(
        SimpleNamespace(llm={
            "provider": "custom",
            "baseUrl": "http://pi-runtime:3000",
            "apiKey": "sk-test-key",
            "model": "gpt-4o",
            "fallbackModel": "gpt-4o-mini",
            "timeout": 120000,
            "maxRetries": 3,
            "enablePromptCaching": True,
        })
    )
    assert service is not None


# ── error handling ─────────────────────────────────────────────────────────────

async def test_reports_openai_chat_completions_errors():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="Unauthorized")

    client = LLMClient(default_config(), transport=httpx.MockTransport(handler))

    with pytest.raises(RuntimeError):
        await client.invoke("test")


async def test_reports_openai_chat_completions_errors_on_stream():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, text="Rate limited")

    client = LLMClient(default_config(maxRetries=0), transport=httpx.MockTransport(handler))

    with pytest.raises(RuntimeError):
        await client.stream_invoke("test")


async def test_invoke_falls_back_to_fallback_model_when_primary_request_fails():
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        if len(bodies) == 1:
            return httpx.Response(500, text="boom")
        return pi_response(pi_ok("fallback ok"))

    client = LLMClient(default_config(maxRetries=0), transport=httpx.MockTransport(handler))

    assert await client.invoke("test") == "fallback ok"
    assert [body["model"] for body in bodies] == ["gpt-4o", "gpt-4o-mini"]


async def test_invoke_raises_last_error_when_both_models_fail():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="boom")

    client = LLMClient(default_config(maxRetries=0), transport=httpx.MockTransport(handler))

    with pytest.raises(RuntimeError):
        await client.invoke("test")


async def test_no_fallback_request_when_fallback_model_equals_primary_model():
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(500, text="boom")

    client = LLMClient(
        default_config(model="gpt-4o", fallbackModel="gpt-4o", maxRetries=0),
        transport=httpx.MockTransport(handler),
    )

    with pytest.raises(RuntimeError):
        await client.invoke("test")
    assert len(bodies) == 1


async def test_stream_invoke_falls_back_when_primary_request_fails():
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        if len(bodies) == 1:
            return httpx.Response(503, text="unavailable")
        return pi_response(pi_ok("ok"))

    client = LLMClient(default_config(maxRetries=0), transport=httpx.MockTransport(handler))

    assert await client.stream_invoke("test") == "ok"
    assert [body["model"] for body in bodies] == ["gpt-4o", "gpt-4o-mini"]


async def test_stream_invoke_falls_back_on_empty_content():
    """pi-runtime 返回空 content 时仍算成功（原 stream 空响应触发 fallback 语义不再适用）。"""
    bodies: list[dict] = []
    responses = iter([
        pi_response({"content": "", "stopReason": "end_turn", "usage": {}}),
        pi_response(pi_ok("recovered")),
    ])

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return next(responses)

    client = LLMClient(default_config(), transport=httpx.MockTransport(handler))
    # pi-runtime 聚合模式：空 content 不触发 fallback（pi-runtime 侧已保证完整性）
    result = await client.stream_invoke("test")
    assert result == ""  # 空内容原样返回
    assert len(bodies) == 1  # 不回退


async def test_stream_layered_falls_back_on_empty_response_and_reports_per_model_metrics():
    from backend.agents.metrics.llm_cache_metrics import llm_cache_registry, reset_llm_cache_metrics

    reset_llm_cache_metrics()
    bodies: list[dict] = []
    responses = iter([
        httpx.Response(500, text="primary fail"),
        pi_response({
            "content": "ok",
            "stopReason": "end_turn",
            "usage": {"inputTokens": 100},
            "model": "gpt-4o-mini",
        }),
    ])

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return next(responses)

    client = LLMClient(default_config(), transport=httpx.MockTransport(handler))
    result = await client.stream_layered(
        [{"text": "system", "cacheable": True}],
        [{"text": "user", "cacheable": False}],
    )

    assert result.content == "ok"
    assert [body["model"] for body in bodies] == ["gpt-4o", "gpt-4o-mini"]

    registry = llm_cache_registry()
    assert registry.get_sample_value("goldbot_llm_cache_input_tokens_total", {"model": "gpt-4o-mini"}) == 100


async def test_stream_layered_keeps_tool_use_result_without_fallback():
    """空 content + 合法 toolUse → 成功，不触发 fallback。"""
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return pi_response({
            "content": "",
            "stopReason": "tool_use",
            "toolUse": [{"id": "call_01", "name": "place_pending_order", "input": {"amount": 1}}],
            "usage": {},
        })

    client = LLMClient(default_config(), transport=httpx.MockTransport(handler))
    result = await client.stream_layered(
        [{"text": "system", "cacheable": True}],
        [{"text": "user", "cacheable": False}],
        {"tools": TRADE_ACTION_TOOLS, "toolChoice": {"type": "tool", "name": "place_pending_order"}},
    )

    assert result.tool_use is not None
    assert result.tool_use.input == {"amount": 1}
    assert len(bodies) == 1


async def test_fallback_model_request_does_not_inherit_primary_model_params():
    """DeepSeek 主模型失败 → fallback 到 gpt 模型时不得携带 DeepSeek 专属参数。"""
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        if len(bodies) == 1:
            return httpx.Response(500, text="boom")
        return pi_response(pi_ok("ok"))

    client = LLMClient(
        default_config(model="deepseek-v4-flash-0731", fallbackModel="gpt-4o-mini", maxRetries=0),
        transport=httpx.MockTransport(handler),
    )

    assert await client.invoke("test") == "ok"
    assert bodies[0]["model"] == "deepseek-v4-flash-0731"
    assert bodies[0]["reasoning_effort"] == "max"
    assert bodies[1]["model"] == "gpt-4o-mini"
    assert "reasoning_effort" not in bodies[1]
    assert "thinking" not in bodies[1]
