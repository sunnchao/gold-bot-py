"""PiClient — 内网 pi-runtime 服务的 Python HTTP 客户端（Spec §2.1）。

实现既有 LlmClient 协议（stream_layered / invoke_layered / stream_invoke /
invoke），全部经由 POST {base_url}/v1/complete（SSE 流式消费，无总时长上限，
仅按逐帧读超时守卫无输出卡死）；战略层循环经由 POST {base_url}/v1/agent/strategic。

- 纯 httpx 实现，无任何第三方 AI SDK 依赖（前置铁律）。
- stopReason=error / 中途断流 / 缺失 done → 抛 PiStopReasonError，绝不发布半截内容。
- stopReason=aborted / HTTP 504 / ReadTimeout → 抛 PiAbortedError，不触发主/备回退。
- 其他主模型 HTTP 4xx/5xx → PiClient 统一切换不同 fallback_model 重试一次。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

import httpx

from backend.agents.agents._support import (
    CacheStats as SupportCacheStats,
)
from backend.agents.agents._support import (
    StreamResult as SupportStreamResult,
)
from backend.agents.agents._support import (
    ToolUse as SupportToolUse,
)

__all__ = [
    "PiAbortedError",
    "PiClient",
    "PiClientConfig",
    "PiStopReasonError",
    "PiStreamResult",
    "build_json_schema_text_format",
]


def build_json_schema_text_format(
    name: str,
    schema: dict[str, Any],
    *,
    strict: bool = True,
    description: str | None = None,
) -> dict[str, Any]:
    """构造 OpenAI Responses 原生结构化输出配置 (`text.format = json_schema`)。"""
    fmt: dict[str, Any] = {
        "type": "json_schema",
        "name": name,
        "strict": strict,
        "schema": schema,
    }
    if description:
        fmt["description"] = description
    return {"format": fmt}

_COMPLETE_PATH = "/v1/complete"
_STRATEGIC_PATH = "/v1/agent/strategic"
_READ_TIMEOUT_SECONDS = 65.0
_CONNECT_TIMEOUT_SECONDS = 10.0
_WRITE_TIMEOUT_SECONDS = 30.0
_POOL_TIMEOUT_SECONDS = 10.0
_VALID_SSE_STOP_REASONS = frozenset({"stop", "toolUse", "end_turn"})


@dataclass(frozen=True)
class PiClientConfig:
    """PiClient 配置。"""

    base_url: str
    main_model: str
    fallback_model: str | None = None
    timeout_seconds: float | None = None
    read_timeout_seconds: float = _READ_TIMEOUT_SECONDS
    connect_timeout_seconds: float = _CONNECT_TIMEOUT_SECONDS
    write_timeout_seconds: float = _WRITE_TIMEOUT_SECONDS
    pool_timeout_seconds: float = _POOL_TIMEOUT_SECONDS
    thinking_disabled: bool = False


class PiStopReasonError(RuntimeError):
    """stopReason=error 或 SSE 异常中断：内容不可信，绝不返回半截结果。"""


class PiAbortedError(RuntimeError):
    """stopReason=aborted / 504 / 空闲读超时：调用被中止，不触发主/备回退。"""


class PiStreamResult(dict[str, Any], SupportStreamResult):
    """stream_layered 返回值：兼容 dict 访问与 _support.StreamResult 协议属性。"""

    def __init__(
        self,
        *,
        content: str,
        cache_stats: SupportCacheStats,
        reasoning: str = "",
        tool_use: SupportToolUse | None = None,
        tool_uses: list[Any] | None = None,
        usage: dict[str, Any] | None = None,
        model: str = "",
    ) -> None:
        dict.__init__(
            self,
            content=content,
            reasoning=reasoning,
            toolUses=tool_uses or [],
            toolUse=tool_use,
            usage=usage or {},
            model=model,
        )
        SupportStreamResult.__init__(self, content=content, cache_stats=cache_stats, tool_use=tool_use)
        self.reasoning = reasoning


class PiClient:
    """对接 pi-runtime 的 LlmClient 协议实现。"""

    def __init__(self, config: PiClientConfig, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._config = config
        self._transport = transport
        self._complete_timeout = httpx.Timeout(
            connect=config.connect_timeout_seconds,
            read=config.read_timeout_seconds,
            write=config.write_timeout_seconds,
            pool=config.pool_timeout_seconds,
        )
        self._strategic_timeout = httpx.Timeout(
            connect=config.connect_timeout_seconds,
            read=config.timeout_seconds,
            write=config.write_timeout_seconds,
            pool=config.pool_timeout_seconds,
        )
        self._client = httpx.AsyncClient(
            base_url=config.base_url.rstrip("/"),
            timeout=self._complete_timeout,
            transport=transport,
        )

    def get_model(self) -> str:
        return self._config.main_model

    def get_cache_strategy(self) -> dict[str, str]:
        lowered = self._config.main_model.lower()
        if any(name in lowered for name in ("kimi", "moonshot", "qwen")):
            return {"type": "prompt_cache_key"}
        return {"type": "auto_prefix"}

    # ------------------------------------------------------------------ 协议
    async def invoke(
        self,
        prompt: str,
        system_message: str | None = None,
        opts: dict[str, Any] | None = None,
    ) -> str:
        """单轮调用（LlmClient 协议；支持透传 Responses `text` 结构化输出配置）。"""
        messages: list[dict[str, str]] = []
        if system_message:
            messages.append({"role": "system", "content": system_message})
        messages.append({"role": "user", "content": prompt})
        result = await self._complete_with_fallback(messages, opts)
        return result.get("content") or ""

    async def invoke_layered(
        self,
        system_blocks: Any,
        user_layers: Any,
        opts: dict[str, Any] | None = None,
    ) -> str:
        """分层调用（LlmClient 协议）：system 块 + user 分层合并为 messages。"""
        messages = self._build_layered_messages(system_blocks, user_layers)
        result = await self._complete_with_fallback(messages, opts)
        return result.get("content") or ""

    async def stream_layered(
        self,
        system_blocks: Any,
        user_layers: Any,
        opts: dict[str, Any] | None = None,
    ) -> PiStreamResult:
        """流式分层调用（LlmClient 协议）：pi-runtime 聚合端点等效非流式。"""
        messages = self._build_layered_messages(system_blocks, user_layers)
        result = await self._complete_with_fallback(messages, opts)
        content = str(result.get("content") or "")
        reasoning = str(result.get("reasoning") or "")
        raw_usage = result.get("usage")
        usage: dict[str, Any] = raw_usage if isinstance(raw_usage, dict) else {}
        raw_input_details = usage.get("input_tokens_details")
        input_details: dict[str, Any] = raw_input_details if isinstance(raw_input_details, dict) else {}
        cache_read = int(
            usage.get("cacheReadTokens")
            or usage.get("cache_read_input_tokens")
            or input_details.get("cached_tokens")
            or 0
        )
        cache_creation = int(
            usage.get("cacheCreationTokens")
            or usage.get("cache_creation_input_tokens")
            or input_details.get("cache_write_tokens")
            or 0
        )
        cache_stats = SupportCacheStats(
            read_tokens=cache_read,
            creation_tokens=cache_creation,
            hit_tokens=cache_read,
            miss_tokens=int(usage.get("cacheMissTokens") or 0),
            input_tokens=int(usage.get("inputTokens") or usage.get("input_tokens") or 0),
        )
        raw_tools = result.get("toolUse") or result.get("tool_uses")
        tool_uses: list[Any]
        if isinstance(raw_tools, dict):
            tool_uses = [raw_tools]
        elif isinstance(raw_tools, list):
            tool_uses = raw_tools
        else:
            tool_uses = []
        first_tool: SupportToolUse | None = None
        for item in tool_uses:
            if isinstance(item, dict) and isinstance(item.get("name"), str):
                raw_input = item.get("input") or item.get("arguments") or {}
                if isinstance(raw_input, dict):
                    first_tool = SupportToolUse(
                        id=str(item.get("id") or ""),
                        name=item["name"],
                        input=raw_input,
                    )
                    break
        return PiStreamResult(
            content=content,
            reasoning=reasoning,
            cache_stats=cache_stats,
            tool_use=first_tool,
            tool_uses=tool_uses,
            usage=usage,
            model=str(result.get("model") or self._config.main_model),
        )

    async def stream_invoke(
        self,
        prompt: str,
        system_message: str | None = None,
        opts: dict[str, Any] | None = None,
    ) -> str:
        """流式单文本调用（LlmClient 协议；可选透传 Responses `text` 结构化输出配置）。"""
        return await self.invoke(prompt, system_message, opts)

    async def responses_complete(
        self,
        *,
        instructions: str | None = None,
        input_items: str | list[dict[str, Any]],
        opts: dict[str, Any] | None = None,
    ) -> PiStreamResult:
        """原生 OpenAI Responses 结构化输入/输出调用（`instructions` + `input` + `text.format`）。"""
        merged_opts: dict[str, Any] = dict(opts or {})
        merged_opts["input"] = input_items
        if instructions:
            merged_opts["instructions"] = instructions
        result = await self._complete_with_fallback([], merged_opts)
        return self._to_stream_result(result)

    def _to_stream_result(self, result: dict[str, Any]) -> PiStreamResult:
        content = str(result.get("content") or "")
        reasoning = str(result.get("reasoning") or "")
        raw_usage = result.get("usage")
        usage: dict[str, Any] = raw_usage if isinstance(raw_usage, dict) else {}
        raw_input_details = usage.get("input_tokens_details")
        input_details: dict[str, Any] = raw_input_details if isinstance(raw_input_details, dict) else {}
        cache_read = int(
            usage.get("cacheReadTokens")
            or usage.get("cache_read_input_tokens")
            or input_details.get("cached_tokens")
            or 0
        )
        cache_creation = int(
            usage.get("cacheCreationTokens")
            or usage.get("cache_creation_input_tokens")
            or input_details.get("cache_write_tokens")
            or 0
        )
        cache_stats = SupportCacheStats(
            read_tokens=cache_read,
            creation_tokens=cache_creation,
            hit_tokens=cache_read,
            miss_tokens=int(usage.get("cacheMissTokens") or 0),
            input_tokens=int(usage.get("inputTokens") or usage.get("input_tokens") or 0),
        )
        raw_tools = result.get("toolUse") or result.get("tool_uses")
        tool_uses: list[Any]
        if isinstance(raw_tools, dict):
            tool_uses = [raw_tools]
        elif isinstance(raw_tools, list):
            tool_uses = raw_tools
        else:
            tool_uses = []
        first_tool: SupportToolUse | None = None
        for item in tool_uses:
            if isinstance(item, dict) and isinstance(item.get("name"), str):
                raw_input = item.get("input") or item.get("arguments") or {}
                if isinstance(raw_input, dict):
                    first_tool = SupportToolUse(
                        id=str(item.get("id") or ""),
                        name=item["name"],
                        input=raw_input,
                    )
                    break
        return PiStreamResult(
            content=content,
            reasoning=reasoning,
            cache_stats=cache_stats,
            tool_use=first_tool,
            tool_uses=tool_uses,
            usage=usage,
            model=str(result.get("model") or self._config.main_model),
        )

    # ------------------------------------------------------------- 战略层端点
    async def run_strategic_agent(self, payload: dict[str, Any]) -> dict[str, Any]:
        """POST /v1/agent/strategic：pi-agent-core 战略层循环。"""
        try:
            response = await self._client.post(
                _STRATEGIC_PATH,
                json=payload,
                timeout=self._strategic_timeout,
            )
        except httpx.TimeoutException as err:
            raise PiAbortedError(f"pi-runtime strategic timeout: {err}") from err
        return self._read_result(response, "strategic")

    # ------------------------------------------------------------------ 内部
    @staticmethod
    def _layer_text(layer: Any) -> str:
        """兼容 UserLayer 对象 / dict / 纯文本三种形态。"""
        if isinstance(layer, str):
            return layer
        if isinstance(layer, dict):
            return str(layer.get("text") or layer.get("content") or "")
        text = getattr(layer, "text", None)
        if text is None:
            text = getattr(layer, "content", "")
        return str(text or "")

    @staticmethod
    def _system_text(block: Any) -> str:
        if isinstance(block, str):
            return block
        if isinstance(block, dict):
            return str(block.get("text") or block.get("content") or "")
        text = getattr(block, "text", None)
        if text is None:
            text = getattr(block, "content", "")
        return str(text or "")

    def _build_layered_messages(
        self, system_blocks: Any, user_layers: Any
    ) -> list[dict[str, str]]:
        messages: list[dict[str, str]] = []
        blocks = system_blocks if isinstance(system_blocks, (list, tuple)) else [system_blocks]
        system_parts = [self._system_text(b) for b in blocks if b is not None]
        system_text = "\n\n".join(p for p in system_parts if p)
        if system_text:
            messages.append({"role": "system", "content": system_text})
        layers = user_layers if isinstance(user_layers, (list, tuple)) else [user_layers]
        for layer in layers:
            text = self._layer_text(layer) if layer is not None else ""
            if text:
                messages.append({"role": "user", "content": text})
        return messages

    async def _complete_with_fallback(
        self,
        messages: list[dict[str, str]],
        opts: Any = None,
    ) -> dict[str, Any]:
        """主模型请求；非 aborted 失败时切换 fallback_model 重试一次。

        opts 可为 dict（两模型共用）或 (model) -> dict 工厂（按模型装配专属参数，
        如 reasoning_effort / thinking / prompt_cache_key，避免跨模型继承）。
        """
        resolve = opts if callable(opts) else (lambda _model: opts or {})
        primary_opts = dict(resolve(self._config.main_model) or {})
        if self._config.thinking_disabled and "thinking" not in primary_opts:
            primary_opts["thinking"] = {"type": "disabled"}
        body = self._build_complete_body(self._config.main_model, messages, primary_opts)
        try:
            return await self._post_complete(body)
        except PiAbortedError:
            raise
        except Exception:
            if not self._config.fallback_model or self._config.fallback_model == self._config.main_model:
                raise
            fallback_opts = dict(resolve(self._config.fallback_model) or {})
            if self._config.thinking_disabled and "thinking" not in fallback_opts:
                fallback_opts["thinking"] = {"type": "disabled"}
            fallback_body = self._build_complete_body(self._config.fallback_model, messages, fallback_opts)
            return await self._post_complete(fallback_body)

    @staticmethod
    def _build_complete_body(
        model: str,
        messages: list[dict[str, str]],
        opts: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"model": model}
        has_responses_input = bool(opts and opts.get("input") is not None)
        if not has_responses_input:
            body["messages"] = messages
        if opts:
            for key in (
                "instructions",
                "input",
                "tools",
                "tool_choice",
                "text",
                "response_format",
                "max_tokens",
                "max_output_tokens",
                "temperature",
                "system",
                "prompt_cache_key",
                "reasoning",
                "reasoning_effort",
                "thinking",
            ):
                if key in opts and opts[key] is not None:
                    body[key] = opts[key]
        return body

    async def _post_complete(self, body: dict[str, Any]) -> dict[str, Any]:
        stream_body = {**body, "stream": True}
        try:
            async with self._client.stream(
                "POST",
                _COMPLETE_PATH,
                json=stream_body,
                headers={"accept": "text/event-stream"},
                timeout=self._complete_timeout,
            ) as response:
                content_type = (response.headers.get("content-type") or "").lower()
                if response.is_success and "text/event-stream" in content_type:
                    return await self._read_sse_complete(response)
                await response.aread()
                return self._read_result(response, "complete")
        except httpx.ReadTimeout as err:
            raise PiAbortedError("pi-runtime complete stream read timeout (idle)") from err
        except httpx.TimeoutException as err:
            raise PiAbortedError(f"pi-runtime complete timeout: {err}") from err
        except (httpx.StreamError, httpx.RemoteProtocolError) as err:
            raise PiStopReasonError(f"pi-runtime complete stream interrupted: {err}") from err

    @staticmethod
    def _handle_sse_event(
        event_name: str,
        data_text: str,
    ) -> dict[str, Any] | None:
        if not data_text:
            return None
        try:
            payload = json.loads(data_text)
        except ValueError as err:
            raise PiStopReasonError("pi-runtime emitted invalid SSE JSON") from err
        if not isinstance(payload, dict):
            raise PiStopReasonError("pi-runtime emitted non-object SSE payload")

        if event_name == "error":
            status = payload.get("status")
            stop_reason = payload.get("stopReason")
            err_code = payload.get("error")
            if status == 504 or stop_reason == "aborted" or err_code == "deadline_exceeded":
                raise PiAbortedError("pi-runtime complete deadline exceeded (HTTP 504)")
            raise PiStopReasonError(
                f"pi-runtime complete stream error: {err_code or stop_reason or status or 'unknown'}"
            )
        if event_name == "done":
            stop_reason = payload.get("stopReason")
            if stop_reason == "aborted":
                raise PiAbortedError("pi-runtime returned stopReason=aborted")
            if stop_reason == "error" or stop_reason not in _VALID_SSE_STOP_REASONS:
                raise PiStopReasonError(f"pi-runtime returned invalid stopReason={stop_reason!r}")
            return payload
        return None

    async def _read_sse_complete(self, response: httpx.Response) -> dict[str, Any]:
        event_name = "message"
        data_lines: list[str] = []
        done_payload: dict[str, Any] | None = None

        async for raw_line in response.aiter_lines():
            line = raw_line.rstrip("\r")
            if line == "":
                if data_lines:
                    result = self._handle_sse_event(event_name, "\n".join(data_lines))
                    event_name = "message"
                    data_lines = []
                    if result is not None:
                        done_payload = result
                else:
                    event_name = "message"
                continue
            if line.startswith(":"):
                continue
            field, _, value = line.partition(":")
            if value.startswith(" "):
                value = value[1:]
            if field == "event":
                event_name = value.strip() or "message"
            elif field == "data":
                data_lines.append(value)

        if data_lines and done_payload is None:
            result = self._handle_sse_event(event_name, "\n".join(data_lines))
            if result is not None:
                done_payload = result

        if done_payload is None:
            raise PiStopReasonError("pi-runtime complete stream ended without done event")
        return done_payload

    @staticmethod
    def _read_result(response: httpx.Response, endpoint: str) -> dict[str, Any]:
        if response.status_code == 504:
            raise PiAbortedError(f"pi-runtime {endpoint} deadline exceeded (HTTP 504)")

        try:
            result = response.json()
        except ValueError:
            result = None
        if isinstance(result, dict) and result.get("stopReason") == "aborted":
            raise PiAbortedError("pi-runtime returned stopReason=aborted")

        if not response.is_success:
            raise RuntimeError(f"pi-runtime {endpoint} endpoint failed: HTTP {response.status_code}")
        if not isinstance(result, dict):
            raise PiStopReasonError("pi-runtime returned a non-object JSON response")
        if result.get("stopReason") == "error":
            raise PiStopReasonError("pi-runtime returned stopReason=error")
        return result

    async def close(self) -> None:
        await self._client.aclose()
