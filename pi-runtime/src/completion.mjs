import { openAICompletionsApi } from '@earendil-works/pi-ai/api/openai-completions.lazy';
import { createModels, createProvider } from '@earendil-works/pi-ai/models';
import { createThinkTagSplitter, extractThinking, splitReasoningAndContent } from './thinking.mjs';

export const STRATEGIC_MODEL = 'qwen4-max';
export const FAST_MODEL = 'deepseek-v4.1-flash';
export const DEFAULT_IDLE_TIMEOUT_MS = 60000;

const provider = 'goldbot-gateway';
const cacheKey = 'gold-analysis';
export const isObject = value => value !== null && typeof value === 'object' && !Array.isArray(value);

export function hasToolCallActivity(toolCalls) {
  if (!Array.isArray(toolCalls) || toolCalls.length === 0) return false;
  return toolCalls.some(call => {
    if (!call || typeof call !== 'object') return false;
    if (typeof call.id === 'string' && call.id.length > 0) return true;
    const fn = call.function;
    if (!fn || typeof fn !== 'object') return false;
    return (typeof fn.name === 'string' && fn.name.length > 0)
      || (typeof fn.arguments === 'string' && fn.arguments.length > 0);
  });
}

export function hasContentActivity(delta) {
  if (!delta || typeof delta !== 'object') return false;
  if (extractThinking(delta).length > 0) return true;
  if (typeof delta.content === 'string' && delta.content.length > 0) return true;
  return hasToolCallActivity(delta.tool_calls);
}

export function createIdleWatchdog(idleTimeoutMs, parentSignal) {
  const controller = new AbortController();
  let timedOut = false;
  let timer;

  const arm = () => {
    clearTimeout(timer);
    if (controller.signal.aborted) return;
    timer = setTimeout(() => {
      timedOut = true;
      controller.abort(new Error(`Idle timeout exceeded (${idleTimeoutMs}ms without content)`));
    }, idleTimeoutMs);
    timer.unref?.();
  };

  const onParentAbort = () => {
    clearTimeout(timer);
    controller.abort(parentSignal.reason);
  };

  if (parentSignal?.aborted) {
    controller.abort(parentSignal.reason);
  } else {
    parentSignal?.addEventListener('abort', onParentAbort, { once: true });
    arm();
  }

  return {
    signal: controller.signal,
    touch: () => arm(),
    stop: () => {
      clearTimeout(timer);
      parentSignal?.removeEventListener('abort', onParentAbort);
    },
    get timedOut() {
      return timedOut;
    },
  };
}

export function createGateway({ baseUrl, apiKey, modelIds, fetch, maxRetries, enablePromptCaching }) {
  const models = createModels({ identity: { attribution: null } });
  models.setProvider(createProvider({
    id: provider,
    auth: { apiKey: { name: 'Gateway key', resolve: async () => ({ auth: { apiKey } }) } },
    api: openAICompletionsApi(),
    models: Array.from(modelIds, id => ({
      id, name: id, api: 'openai-completions', provider, baseUrl,
      input: ['text'], reasoning: true, contextWindow: 128000, maxTokens: 32768,
      cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
      compat: {
        maxTokensField: 'max_tokens', supportsDeveloperRole: false, supportsStrictMode: false,
        supportsStore: false, supportsFinishReason: true, supportsReasoningEffort: true,
        requiresReasoningContentOnAssistantMessages: true,
      },
    })),
  }));

  return {
    model: id => models.getModel(provider, id),
    stream(model, context, options = {}) {
      const {
        requestCacheKey,
        thinking,
        reasoningEffort,
        reasoning,
        onProviderStreamEvent,
        ...streamOptions
      } = options;
      const samplingParams = {};
      if (thinking !== undefined) {
        samplingParams.thinking = thinking;
      } else if (reasoning !== undefined) {
        samplingParams.thinking = { type: 'enabled' };
      }
      if (reasoningEffort !== undefined) {
        samplingParams.reasoning_effort = reasoningEffort;
      } else if (reasoning !== undefined) {
        samplingParams.reasoning_effort = reasoning;
      }
      if (enablePromptCaching || requestCacheKey === cacheKey) {
        samplingParams.prompt_cache_key = cacheKey;
      }
      return models.stream(model, context, {
        ...streamOptions, fetch, maxRetries, cacheRetention: 'none', samplingParams,
        maxTokens: options.maxTokens ?? 32768,
        onProviderStreamEvent,
      });
    },
  };
}

export function completionTools(body) {
  if (body.tools !== undefined && !Array.isArray(body.tools)) return null;
  const tools = (body.tools ?? []).map(entry => {
    const tool = entry?.type === 'function' ? entry.function : entry;
    return { name: tool?.name, description: tool?.description ?? '', parameters: tool?.parameters ?? tool?.input_schema };
  });
  if (tools.some(tool => typeof tool.name !== 'string' || !/^[\w-]{1,64}$/.test(tool.name)
    || typeof tool.description !== 'string' || !isObject(tool.parameters))) return null;
  if (new Set(tools.map(tool => tool.name)).size !== tools.length) return null;

  const choice = body.tool_choice;
  let toolChoice = isObject(choice) ? choice.type : choice;
  if (toolChoice === 'tool' || toolChoice === 'function') {
    const name = choice.name ?? choice.function?.name;
    if (!tools.some(tool => tool.name === name)) return null;
    toolChoice = { type: 'function', function: { name } };
  } else {
    if (toolChoice === 'any') toolChoice = 'required';
    if (toolChoice !== undefined && !['auto', 'none', 'required'].includes(toolChoice)) return null;
    if (!tools.length && toolChoice === 'required') return null;
  }
  return { tools, toolChoice };
}

function usageTotals(usage, raw) {
  const billing = raw?.billing_usage?.openai_usage;
  const cacheReadTokens = raw?.cache_read_input_tokens ?? raw?.prompt_cache_hit_tokens
    ?? raw?.prompt_tokens_details?.cached_tokens ?? billing?.prompt_tokens_details?.cached_tokens
    ?? raw?.cached_tokens ?? usage.cacheRead;
  const cacheCreationTokens = raw?.cache_creation_input_tokens ?? raw?.prompt_tokens_details?.cache_write_tokens
    ?? billing?.prompt_tokens_details?.cache_write_tokens ?? usage.cacheWrite;
  const inputTokens = raw?.prompt_tokens ?? billing?.prompt_tokens
    ?? (raw?.input_tokens !== undefined ? raw.input_tokens + cacheReadTokens + cacheCreationTokens : undefined)
    ?? (usage.input + usage.cacheRead + usage.cacheWrite);
  const outputTokens = raw?.completion_tokens ?? billing?.completion_tokens ?? usage.output;
  return { inputTokens, outputTokens, cacheReadTokens, cacheCreationTokens,
    totalTokens: inputTokens + outputTokens, cacheMissTokens: raw?.prompt_cache_miss_tokens ?? 0 };
}

export async function complete(
  gateway,
  body,
  { tools, toolChoice },
  signalOrOptions,
) {
  const opts = signalOrOptions instanceof AbortSignal
    ? { signal: signalOrOptions }
    : (signalOrOptions ?? {});
  const { signal, idleTimeoutMs = DEFAULT_IDLE_TIMEOUT_MS, onEvent } = opts;

  const startedAt = Date.now();
  let firstContentAt = null;
  const indices = new Map();
  let rawUsage;
  let seenProviderFrame = false;
  const reasoningParts = [];
  const contentParts = [];

  const thinkTagSplitter = createThinkTagSplitter({
    onReasoning: delta => {
      reasoningParts.push(delta);
      onEvent?.('reasoning', { delta });
    },
    onContent: delta => {
      contentParts.push(delta);
      onEvent?.('content', { delta });
    },
  });

  const watchdog = createIdleWatchdog(idleTimeoutMs, signal);
  let result;
  try {
    result = await gateway.stream(gateway.model(body.model), {
      systemPrompt: body.messages[0]?.role === 'system' ? body.messages[0].content : body.system,
      messages: body.messages.filter(message => message.role === 'user').map(message => ({ ...message, timestamp: 0 })),
      tools,
    }, {
      signal: watchdog.signal,
      maxTokens: body.max_tokens,
      temperature: body.temperature ?? 0.1,
      toolChoice,
      requestCacheKey: body.prompt_cache_key,
      thinking: body.thinking,
      reasoningEffort: body.reasoning_effort,
      onProviderStreamEvent: frame => {
        seenProviderFrame = true;
        const choice = frame?.choices?.[0];
        rawUsage = frame?.usage ?? choice?.usage ?? rawUsage;
        for (const [pos, call] of (choice?.delta?.tool_calls ?? []).entries()) {
          if (call.id) indices.set(call.id, Number.isSafeInteger(call.index) ? call.index : pos);
        }
        const delta = choice?.delta;
        if (!delta || typeof delta !== 'object') return;
        const nativeReasoning = extractThinking(delta);
        const rawContent = typeof delta.content === 'string' && delta.content.length > 0 ? delta.content : '';
        const toolActive = hasToolCallActivity(delta.tool_calls);
        if (nativeReasoning || rawContent || toolActive) {
          if (firstContentAt === null) firstContentAt = Date.now();
          watchdog.touch();
        }
        if (nativeReasoning) {
          reasoningParts.push(nativeReasoning);
          onEvent?.('reasoning', { delta: nativeReasoning });
        }
        if (rawContent) {
          thinkTagSplitter.push(rawContent);
        }
        if (toolActive) {
          onEvent?.('tool_call', { active: true });
        }
      },
    }).result();
  } finally {
    watchdog.stop();
  }

  thinkTagSplitter.flush();
  const timing = {
    firstContentMs: firstContentAt !== null ? firstContentAt - startedAt : null,
    durationMs: Date.now() - startedAt,
  };

  if (watchdog.timedOut) return { stopReason: 'aborted', timedOut: true, timing };
  if (signal?.aborted) return { stopReason: 'aborted', timedOut: false, timing };
  if (!['stop', 'toolUse'].includes(result.stopReason)) {
    return {
      stopReason: result.stopReason,
      ...(result.errorMessage ? { errorMessage: result.errorMessage } : {}),
      timedOut: false,
      timing,
    };
  }

  if (!seenProviderFrame) {
    for (const block of result.content) {
      if (block.type === 'thinking' && typeof block.thinking === 'string' && block.thinking) {
        reasoningParts.push(block.thinking);
      } else if (block.type === 'text' && typeof block.text === 'string' && block.text) {
        const split = splitReasoningAndContent(block.text);
        if (split.reasoning) reasoningParts.push(split.reasoning);
        if (split.content) contentParts.push(split.content);
      }
    }
  }

  const first = result.content.filter(block => block.type === 'toolCall' && !block.argumentsError
    && isObject(block.arguments) && tools.some(tool => tool.name === block.name))
    .sort((left, right) => (indices.get(left.id) ?? Infinity) - (indices.get(right.id) ?? Infinity))[0];

  return {
    model: body.model,
    content: contentParts.join(''),
    reasoning: reasoningParts.join(''),
    stopReason: result.stopReason,
    toolUse: first ? { id: first.id, name: first.name, input: first.arguments } : null,
    usage: usageTotals(result.usage, rawUsage),
    rawUsage: rawUsage ?? null,
    timing,
  };
}
