"""PiClient — 内网 pi-runtime 服务的 Python HTTP 客户端（Spec §2.1）。

实现既有 LlmClient 协议（stream_layered / invoke_layered / stream_invoke /
invoke），全部经由 POST {base_url}/v1/complete 聚合推理端点；战略层循环经由
POST {base_url}/v1/agent/strategic（run_strategic_agent）。

- 纯 httpx 实现，无任何第三方 AI SDK 依赖（前置铁律）。
- stopReason=error → 抛 RuntimeError，绝不发布半截内容。
- stopReason=aborted 或 HTTP 504 → 抛 PiAbortedError，不触发主/备回退。
- 其他主模型 HTTP 4xx/5xx → PiClient 统一切换 fallback_model 重试一次。
"""

from __future__ import annotations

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

__all__ = ["PiAbortedError", "PiClient", "PiClientConfig", "PiStopReasonError", "PiStreamResult"]

_COMPLETE_PATH = "/v1/complete"
_STRATEGIC_PATH = "/v1/agent/strategic"
_TIMEOUT_SECONDS = 120.0


@dataclass(frozen=True)
class PiClientConfig:
    """PiClient 配置。"""

    base_url: str
    main_model: str
    fallback_model: str | None = None
    timeout_seconds: float = _TIMEOUT_SECONDS


class PiStopReasonError(RuntimeError):
    """stopReason=error：网关侧失败，内容不可信。"""


class PiAbortedError(RuntimeError):
    """stopReason=aborted：调用被中止，不触发主/备回退。"""


class PiStreamResult(dict[str, Any], SupportStreamResult):
    """stream_layered 返回值：兼容 dict 访问与 _support.StreamResult 协议属性。"""

    def __init__(
        self,
        *,
        content: str,
        cache_stats: SupportCacheStats,
        tool_use: SupportToolUse | None = None,
        tool_uses: list[Any] | None = None,
        usage: dict[str, Any] | None = None,
        model: str = "",
    ) -> None:
        dict.__init__(
            self,
            content=content,
            toolUses=tool_uses or [],
            toolUse=tool_use,
            usage=usage or {},
            model=model,
        )
        SupportStreamResult.__init__(self, content=content, cache_stats=cache_stats, tool_use=tool_use)


class PiClient:
    """对接 pi-runtime 的 LlmClient 协议实现。"""

    def __init__(self, config: PiClientConfig, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._config = config
        self._transport = transport
        self._client = httpx.AsyncClient(
            base_url=config.base_url.rstrip("/"),
            timeout=config.timeout_seconds,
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
    async def invoke(self, prompt: str, system_message: str | None = None) -> str:
        """单轮非流式调用（LlmClient 协议）。"""
        messages: list[dict[str, str]] = []
        if system_message:
            messages.append({"role": "system", "content": system_message})
        messages.append({"role": "user", "content": prompt})
        result = await self._complete_with_fallback(messages)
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
        raw_usage = result.get("usage")
        usage: dict[str, Any] = raw_usage if isinstance(raw_usage, dict) else {}
        cache_stats = SupportCacheStats(
            read_tokens=int(usage.get("cacheReadTokens") or usage.get("cache_read_input_tokens") or 0),
            creation_tokens=int(usage.get("cacheCreationTokens") or usage.get("cache_creation_input_tokens") or 0),
            hit_tokens=int(usage.get("cacheReadTokens") or usage.get("cache_read_input_tokens") or 0),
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
            cache_stats=cache_stats,
            tool_use=first_tool,
            tool_uses=tool_uses,
            usage=usage,
            model=str(result.get("model") or self._config.main_model),
        )

    async def stream_invoke(self, prompt: str, system_message: str | None = None) -> str:
        """流式单文本调用（LlmClient 协议）。"""
        return await self.invoke(prompt, system_message)

    # ------------------------------------------------------------- 战略层端点
    async def run_strategic_agent(self, payload: dict[str, Any]) -> dict[str, Any]:
        """POST /v1/agent/strategic：pi-agent-core 战略层循环。"""
        response = await self._client.post(_STRATEGIC_PATH, json=payload)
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
        body = self._build_complete_body(self._config.main_model, messages, resolve(self._config.main_model))
        try:
            return await self._post_complete(body)
        except PiAbortedError:
            raise
        except Exception:
            if not self._config.fallback_model or self._config.fallback_model == self._config.main_model:
                raise
            fallback_opts = resolve(self._config.fallback_model)
            fallback_body = self._build_complete_body(self._config.fallback_model, messages, fallback_opts)
            return await self._post_complete(fallback_body)

    @staticmethod
    def _build_complete_body(
        model: str,
        messages: list[dict[str, str]],
        opts: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"model": model, "messages": messages}
        if opts:
            for key in (
                "tools",
                "tool_choice",
                "max_tokens",
                "temperature",
                "system",
                "prompt_cache_key",
                "reasoning_effort",
                "thinking",
            ):
                if key in opts and opts[key] is not None:
                    body[key] = opts[key]
        return body

    async def _post_complete(self, body: dict[str, Any]) -> dict[str, Any]:
        response = await self._client.post(_COMPLETE_PATH, json=body)
        return self._read_result(response, "complete")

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
