"""OpenAI-compatible Chat Completions 客户端（Pi-runtime 实现）。

通过内网 pi-runtime POST /v1/complete 聚合推理端点，提供与原 LangChain
版本完全相同的公共 API，但实现层从 ChatOpenAI 切换为纯 httpx PiClient。

Spec §2.1 前置铁律：此文件不得导入任何第三方 AI SDK 依赖。

功能保留：
- 分层请求（system 块 / user 分层 / tools + tool_choice 映射）
- 缓存策略探测（deepseek→auto_prefix；kimi/moonshot/qwen→prompt_cache_key；等）
- usage → CacheStats 映射（cache_read / cache_creation / cached_tokens 等变体）
- fallback 模型兜底（由 PiClient 统一控制，本层不叠加重试）
- stopReason=error → RuntimeError；stopReason=aborted → 不触发回退
"""

from __future__ import annotations

import importlib
import json
from dataclasses import asdict, dataclass, field
from typing import Any, TypeVar

import httpx

from backend.agents.tools.pi_client import (
    PiAbortedError,
    PiClient,
    PiClientConfig,
    PiStopReasonError,
)
from backend.agents.utils.logger import get_logger

__all__ = [
    "CacheStats",
    "CacheStrategy",
    "ChatCompletionsStreamResult",
    "LLMClient",
    "LLMClientConfig",
    "LAYER_SEPARATOR",
    "LlmClientService",
    "StreamLayeredResult",
    "StreamResultDict",
    "SystemBlock",
    "ToolUse",
    "UserLayer",
    "compute_cache_hit_rate",
    "detect_cache_strategy",
]

DEFAULT_MAX_TOKENS = 16384
DEFAULT_TEMPERATURE = 0.1
# 思考模型：思考 token 计入 completion，正文预算需相应放大。
THINKING_MAX_TOKENS = 32768
MAX_REASONING_EFFORT = "max"
LAYER_SEPARATOR = "\n\n----------------------------------------\n\n"

ResponseT = TypeVar("ResponseT")

CacheStrategyType = str
# 'auto_prefix' | 'prompt_cache_key' | 'auto_prefix_unstable' | 'none'


@dataclass(frozen=True)
class CacheStrategy:
    type: str

    def get(self, key: str, default: Any = None) -> Any:
        """兼容 dict 风格访问（_support stub 返回 dict）。"""
        return getattr(self, key, default)


@dataclass(frozen=True)
class SystemBlock:
    text: str
    cacheable: bool


@dataclass(frozen=True)
class UserLayer:
    text: str
    cacheable: bool


@dataclass(frozen=True)
class CacheStats:
    readTokens: int = 0
    creationTokens: int = 0
    hitTokens: int = 0
    missTokens: int = 0
    inputTokens: int = 0


def compute_cache_hit_rate(stats: Any) -> float:
    """缓存命中率 = cache_read_input_tokens / input_tokens。"""
    if not stats.inputTokens or stats.inputTokens <= 0:
        return 0
    return stats.readTokens / stats.inputTokens


_MODEL_CACHE_PATTERNS: list[tuple[list[str], CacheStrategy]] = [
    (["deepseek"], CacheStrategy(type="auto_prefix")),
    (["gpt-", "gpt4", "gpt-4", "-o1", "-o3", "-o4"], CacheStrategy(type="auto_prefix")),
    (["moonshot", "kimi", "qwen"], CacheStrategy(type="prompt_cache_key")),
    (["glm", "chatglm"], CacheStrategy(type="auto_prefix_unstable")),
    (["minimax", "abab"], CacheStrategy(type="none")),
]


def detect_cache_strategy(model: str, enable_prompt_caching: bool) -> CacheStrategy:
    if not enable_prompt_caching:
        return CacheStrategy(type="none")

    model_lower = model.lower()
    for keywords, strategy in _MODEL_CACHE_PATTERNS:
        if any(keyword in model_lower for keyword in keywords):
            return strategy

    return CacheStrategy(type="auto_prefix")


def _is_deepseek_model(model: str) -> bool:
    """DeepSeek 推理模型：reasoning_effort=high + 关闭 thinking 输出。"""
    return "deepseek" in model.lower()


def _is_thinking_model(model: str) -> bool:
    """思考模型（qwen4-max、kimi-k3.1-pro 等）：开启 max 思考。"""
    model_lower = model.lower()
    return any(name in model_lower for name in ("kimi", "moonshot", "qwen"))


@dataclass(frozen=True)
class LLMClientConfig:
    provider: str
    baseUrl: str
    apiKey: str
    model: str
    fallbackModel: str
    timeout: int
    maxRetries: int
    enablePromptCaching: bool


@dataclass(frozen=True)
class ToolUse:
    id: str
    name: str
    input: dict[str, Any]


@dataclass
class PendingToolUse:
    id: str
    name: str
    inputJson: str


@dataclass
class ChatCompletionsStreamResult:
    """兼容导出：stream_layered 的返回值形态（content + cacheStats + toolUse）。"""

    content: str
    chunks: int = 0
    cacheStats: CacheStats = field(default_factory=CacheStats)
    toolUse: ToolUse | None = None


class StreamResultDict(dict[str, Any]):
    """stream_layered 返回值：dict 接口（兼容旧测试）+ 属性访问（兼容调用方）。

    - dict 键保持旧 camelCase：content / cacheStats / toolUse
    - 属性保持 _support.StreamResult 契约：content / cache_stats / tool_use
    """

    def __init__(self, content: str, cache_stats: CacheStats, tool_use: ToolUse | None = None) -> None:
        super().__init__(content=content, cacheStats=cache_stats, toolUse=tool_use)

    @property
    def content(self) -> str:
        return self["content"]

    @property
    def cache_stats(self) -> CacheStats:
        return self["cacheStats"]

    @property
    def tool_use(self) -> ToolUse | None:
        return self["toolUse"]


StreamLayeredResult = StreamResultDict


def _as_blocks(items: Any, block_type: Any) -> list[Any]:
    result: list[Any] = []
    for item in items or []:
        if isinstance(item, block_type):
            result.append(item)
        elif isinstance(item, dict):
            result.append(block_type(text=item["text"], cacheable=bool(item.get("cacheable", True))))
        elif hasattr(item, "text"):
            result.append(block_type(text=str(item.text), cacheable=bool(getattr(item, "cacheable", True))))
    return result


def _as_number(value: Any) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


class LLMClient:
    """pi-runtime /v1/complete 后端的 OpenAI-compatible Chat Completions 客户端。

    公共 API 与原 ChatOpenAI 版本完全相同；内部改为 PiClient HTTP 实现。
    """

    def __init__(self, config: LLMClientConfig, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._config = config
        self._cache_strategy = detect_cache_strategy(config.model, config.enablePromptCaching)
        self._pi = PiClient(
            PiClientConfig(
                base_url=config.baseUrl,
                main_model=config.model,
                fallback_model=config.fallbackModel or None,
                timeout_seconds=config.timeout / 1000.0,
            ),
            transport=transport,
        )

    # ------------------------------------------------------------------ 纯逻辑

    def get_cache_strategy(self) -> CacheStrategy:
        return CacheStrategy(type=self._cache_strategy.type)

    def get_model(self) -> str:
        return self._config.model

    # ------------------------------------------------------------------ 消息构建

    def _build_messages(self, prompt: str, system_message: str | None = None) -> list[dict[str, str]]:
        messages: list[dict[str, str]] = []
        if system_message:
            messages.append({"role": "system", "content": system_message})
        messages.append({"role": "user", "content": prompt})
        return messages

    def _combine_user_messages(self, user_messages: list[str]) -> str:
        return LAYER_SEPARATOR.join(user_messages)

    def _build_layered_messages(
        self,
        system_blocks: list[SystemBlock],
        user_layers: list[UserLayer],
    ) -> list[dict[str, str]]:
        system_message = "\n\n".join(block.text for block in system_blocks)
        messages: list[dict[str, str]] = []
        if system_message:
            messages.append({"role": "system", "content": system_message})
        messages.extend({"role": "user", "content": layer.text} for layer in user_layers)
        return messages

    # ------------------------------------------------------------------ 请求体装配

    def _build_complete_opts(self, model: str, tools_opts: dict[str, Any]) -> dict[str, Any]:
        """为给定 model 组装模型相关参数与工具参数，透传给 pi-runtime /v1/complete。"""
        opts: dict[str, Any] = {}

        cache_strategy = detect_cache_strategy(model, self._config.enablePromptCaching)
        if cache_strategy.type == "prompt_cache_key":
            opts["prompt_cache_key"] = "gold-analysis"

        if _is_deepseek_model(model):
            opts["reasoning_effort"] = MAX_REASONING_EFFORT
            opts["thinking"] = {"type": "disabled"}

        if _is_thinking_model(model):
            opts["reasoning_effort"] = MAX_REASONING_EFFORT
            opts["thinking"] = {"type": "enabled"}
            opts["max_tokens"] = max(DEFAULT_MAX_TOKENS, THINKING_MAX_TOKENS)
        else:
            opts["max_tokens"] = DEFAULT_MAX_TOKENS

        if tools_opts.get("tools"):
            openai_tools = self._to_openai_tools(tools_opts["tools"])
            opts["tools"] = openai_tools
            opts["tool_choice"] = self._resolve_tool_choice(tools_opts)

        for passthrough_key in ("text", "response_format", "max_output_tokens", "reasoning"):
            if tools_opts.get(passthrough_key) is not None:
                opts[passthrough_key] = tools_opts[passthrough_key]

        return opts

    # ------------------------------------------------------------------ 工具映射

    @staticmethod
    def _to_openai_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [
            {
                "type": "function",
                "function": {
                    "name": tool["name"],
                    "description": tool.get("description", ""),
                    "parameters": tool["input_schema"],
                },
            }
            for tool in tools
        ]

    @staticmethod
    def _resolve_tool_choice(opts: dict[str, Any]) -> str | dict[str, Any]:
        """镜像 TS toolChoice 映射；兼容 snake_case（tool_choice）与 camelCase（toolChoice）。"""
        raw = opts.get("tool_choice", opts.get("toolChoice"))
        if not isinstance(raw, dict):
            return "auto"
        choice_type = raw.get("type")
        if choice_type == "any":
            return "required"
        if choice_type == "tool":
            return {"type": "function", "function": {"name": raw.get("name")}}
        if choice_type in ("auto", "none"):
            return choice_type
        return "auto"

    # ------------------------------------------------------------------ usage

    def _read_cache_usage(self, usage: Any, current: CacheStats) -> CacheStats:
        if usage is None or not isinstance(usage, dict):
            return current

        read_tokens = _as_number(usage.get("cache_read_input_tokens"))
        creation_tokens = _as_number(usage.get("cache_creation_input_tokens"))
        input_tokens = _as_number(usage.get("input_tokens"))
        prompt_tokens = _as_number(usage.get("prompt_tokens"))

        # DeepSeek-native cache fields
        deepseek_hit_tokens = _as_number(usage.get("prompt_cache_hit_tokens"))
        deepseek_miss_tokens = _as_number(usage.get("prompt_cache_miss_tokens"))

        # OpenAI-style cached tokens (Chat Completions prompt_tokens_details + Responses input_tokens_details)
        prompt_details = usage.get("prompt_tokens_details")
        input_details = usage.get("input_tokens_details")
        openai_cached_tokens = (
            _as_number(input_details.get("cached_tokens"))
            if isinstance(input_details, dict) and _as_number(input_details.get("cached_tokens")) is not None
            else (_as_number(prompt_details.get("cached_tokens")) if isinstance(prompt_details, dict) else None)
        )
        billing_usage = usage.get("billing_usage")
        openai_usage = billing_usage.get("openai_usage") if isinstance(billing_usage, dict) else None
        nested_details = openai_usage.get("prompt_tokens_details") if isinstance(openai_usage, dict) else None
        nested_cached_tokens = (
            _as_number(nested_details.get("cached_tokens")) if isinstance(nested_details, dict) else None
        )

        gateway_cached_tokens = _as_number(usage.get("cached_tokens"))

        read = read_tokens if read_tokens is not None else current.readTokens
        created = creation_tokens if creation_tokens is not None else current.creationTokens
        fresh = (
            input_tokens
            if input_tokens is not None
            else (prompt_tokens if prompt_tokens is not None else current.inputTokens)
        )
        hit = (
            deepseek_hit_tokens
            if deepseek_hit_tokens is not None
            else (
                openai_cached_tokens
                if openai_cached_tokens is not None
                else (
                    nested_cached_tokens
                    if nested_cached_tokens is not None
                    else (gateway_cached_tokens if gateway_cached_tokens is not None else current.hitTokens)
                )
            )
        )
        miss = deepseek_miss_tokens if deepseek_miss_tokens is not None else current.missTokens

        return CacheStats(
            readTokens=int(read),
            creationTokens=int(created),
            hitTokens=int(hit),
            missTokens=int(miss),
            inputTokens=int(fresh),
        )

    def _cache_stats_from_pi_usage(self, usage: Any) -> CacheStats:
        """从 pi-runtime 响应的 usage 对象提取 CacheStats（兼容 Responses input_tokens_details）。"""
        if usage is None or not isinstance(usage, dict):
            return CacheStats()
        raw_input_details = usage.get("input_tokens_details")
        input_details: dict[str, Any] = raw_input_details if isinstance(raw_input_details, dict) else {}
        input_tokens = int(usage.get("inputTokens") or usage.get("input_tokens") or 0)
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
        return CacheStats(
            readTokens=cache_read,
            creationTokens=cache_creation,
            hitTokens=cache_read,
            inputTokens=input_tokens,
        )

    # ------------------------------------------------------------------ 工具调用解析

    @staticmethod
    def _parse_tool_use(response: dict[str, Any]) -> ToolUse | None:
        """从 pi-runtime 响应中提取 ToolUse（toolUse 或 tool_uses 数组）。"""
        logger = get_logger()
        raw_list = response.get("toolUse") or response.get("tool_uses") or []
        if isinstance(raw_list, dict):
            raw_list = [raw_list]
        for item in raw_list:
            if not isinstance(item, dict):
                continue
            name = item.get("name") or ""
            tool_id = item.get("id") or ""
            input_raw = item.get("input") or item.get("arguments") or {}
            if isinstance(input_raw, str):
                try:
                    input_raw = json.loads(input_raw)
                except (ValueError, TypeError) as err:
                    logger.warn(
                        {"err": str(err), "rawJson": input_raw},
                        "tool_use input parse failed",
                    )
                    continue
            if isinstance(input_raw, dict):
                return ToolUse(id=tool_id, name=name, input=input_raw)
        return None

    # ------------------------------------------------------------------ 对外方法

    async def invoke(
        self,
        prompt: str,
        system_message: str | None = None,
        opts: dict[str, Any] | None = None,
    ) -> str:
        """非流式 invoke：发送 /v1/complete 请求返回文本；主模型失败时回退 fallback。"""
        messages = self._build_messages(prompt, system_message)
        extra = opts or {}

        def opts_factory(model: str) -> dict[str, Any]:
            return self._build_complete_opts(model, extra)

        try:
            result = await self._pi._complete_with_fallback(messages, opts_factory)
        except (PiStopReasonError, RuntimeError) as err:
            raise RuntimeError(str(err)) from err
        return result.get("content") or ""

    async def stream_invoke(
        self,
        prompt: str,
        system_message: str | None = None,
        opts: dict[str, Any] | None = None,
    ) -> str:
        """流式 invoke（pi-runtime 聚合端点等效非流式）；主模型失败时回退 fallback。"""
        return await self.invoke(prompt, system_message, opts)

    async def stream_layered(
        self,
        system_blocks: list[SystemBlock],
        user_layers: list[UserLayer],
        opts: dict[str, Any] | None = None,
    ) -> StreamResultDict:
        """策略感知的分层流式调用；主模型失败时回退 fallback（由 PiClient 统一控制）。"""
        tools_opts = opts or {}
        messages = self._build_layered_messages(
            _as_blocks(system_blocks, SystemBlock),
            _as_blocks(user_layers, UserLayer),
        )

        def opts_factory(model: str) -> dict[str, Any]:
            return self._build_complete_opts(model, tools_opts)

        try:
            result = await self._pi._complete_with_fallback(messages, opts_factory)
        except (PiStopReasonError, PiAbortedError, RuntimeError) as err:
            raise RuntimeError(str(err)) from err

        content = result.get("content") or ""
        cache_stats = self._cache_stats_from_pi_usage(result.get("usage"))
        tool_use = self._parse_tool_use(result)
        model = result.get("model") or self._config.model
        _record_llm_cache_usage(cache_stats, model)
        return StreamResultDict(content=content, cache_stats=cache_stats, tool_use=tool_use)

    async def stream_invoke_layered(self, system_message: str, user_messages: list[str]) -> str:
        """@deprecated 兼容包装：保持旧的合并单 user 消息请求形态。"""
        return await self.stream_invoke(self._combine_user_messages(user_messages), system_message)

    async def invoke_layered(
        self,
        system_message: str | list[SystemBlock],
        user_messages: list[str] | list[UserLayer],
        opts: dict[str, Any] | None = None,
    ) -> str:
        """非流式分层调用；主模型失败时回退 fallback（空内容不触发，保持原语义）。

        system_message 为 str 时走旧的合并消息路径。
        """
        tools_opts = opts or {}
        if isinstance(system_message, str):
            messages = self._build_messages(
                self._combine_user_messages([str(m) for m in user_messages]),
                system_message,
            )
        else:
            messages = self._build_layered_messages(
                _as_blocks(system_message, SystemBlock),
                _as_blocks(user_messages, UserLayer),
            )

        def opts_factory(model: str) -> dict[str, Any]:
            return self._build_complete_opts(model, tools_opts)

        try:
            result = await self._pi._complete_with_fallback(messages, opts_factory)
        except (PiStopReasonError, RuntimeError) as err:
            raise RuntimeError(str(err)) from err
        return result.get("content") or ""


def _record_llm_cache_usage(stats: CacheStats, model: str) -> None:
    """metrics.recordLlmCacheUsage 动态接入，缺失时静默跳过。"""
    try:
        module = importlib.import_module("backend.agents.metrics.llm_cache_metrics")
        record = module.record_llm_cache_usage
        record(asdict(stats), model)
    except (ImportError, AttributeError):
        pass


class LlmClientService(LLMClient):
    """镜像 LlmClientService：由 AppConfigService 构造。"""

    def __init__(self, config: Any) -> None:
        import os

        llm = config.llm
        pi_url = getattr(config, "pi_runtime_url", None) or os.environ.get("PI_RUNTIME_URL") or llm["baseUrl"]
        super().__init__(
            LLMClientConfig(
                provider=llm["provider"],
                baseUrl=str(pi_url).strip() or llm["baseUrl"],
                apiKey=llm["apiKey"],
                model=llm["model"],
                fallbackModel=llm["fallbackModel"],
                timeout=llm["timeout"],
                maxRetries=llm["maxRetries"],
                enablePromptCaching=llm["enablePromptCaching"],
            )
        )
