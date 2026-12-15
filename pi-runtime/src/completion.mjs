import { openAICompletionsApi } from '@earendil-works/pi-ai/api/openai-completions.lazy';
import { openAIResponsesApi } from '@earendil-works/pi-ai/api/openai-responses.lazy';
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

/**
 * 检测 OpenAI Responses SSE 事件或 Chat Completions chunk 是否包含真实内容/推理/工具增量（用于空闲看门狗重置）。
 * response.created / response.in_progress / 空 delta / 仅 usage 尾帧一律返回 false。
 */
export function hasProviderEventActivity(event) {
  if (!event || typeof event !== 'object') return false;
  if (Array.isArray(event.choices)) {
    return hasContentActivity(event.choices[0]?.delta);
  }
  switch (event.type) {
    case 'response.output_text.delta':
    case 'response.refusal.delta':
    case 'response.reasoning_summary_text.delta':
    case 'response.reasoning_text.delta':
    case 'response.function_call_arguments.delta':
    case 'response.custom_tool_call_input.delta':
      return typeof event.delta === 'string' && event.delta.length > 0;
    case 'response.output_item.added': {
      const item = event.item;
      if (!item || typeof item !== 'object') return false;
      if (item.type === 'function_call') {
        return (typeof item.name === 'string' && item.name.length > 0)
          || (typeof item.call_id === 'string' && item.call_id.length > 0);
      }
      return false;
    }
    default:
      return false;
  }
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

export function createGateway({
  baseUrl,
  apiKey,
  modelIds,
  chatCompletionsModels = [],
  fetch,
  maxRetries,
  enablePromptCaching,
}) {
  const chatModels = new Set(
    Array.from(chatCompletionsModels ?? [], id => String(id).trim()).filter(Boolean),
  );
  // 硬约束：战略主模型始终走 OpenAI Responses (/v1/responses)
  chatModels.delete(STRATEGIC_MODEL);

  const models = createModels({ identity: { attribution: null } });
  models.setProvider(createProvider({
    id: provider,
    auth: { apiKey: { name: 'Gateway key', resolve: async () => ({ auth: { apiKey } }) } },
    api: {
      'openai-responses': openAIResponsesApi(),
      'openai-completions': openAICompletionsApi(),
    },
    models: Array.from(modelIds, id => (chatModels.has(id)
      ? {
          id,
          name: id,
          api: 'openai-completions',
          provider,
          baseUrl,
          input: ['text'],
          reasoning: true,
          contextWindow: 128000,
          maxTokens: 32768,
          thinkingLevelMap: { off: null },
          cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
          compat: {
            supportsStore: false,
            supportsDeveloperRole: false,
            supportsReasoningEffort: true,
            supportsUsageInStreaming: true,
            supportsFinishReason: true,
            supportsStrictMode: false,
            supportsLongCacheRetention: false,
            maxTokensField: 'max_tokens',
            promptCacheKeyMode: 'auto',
          },
        }
      : {
          id,
          name: id,
          api: 'openai-responses',
          provider,
          baseUrl,
          input: ['text'],
          reasoning: true,
          contextWindow: 128000,
          maxTokens: 32768,
          thinkingLevelMap: { off: null },
          cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
          compat: {
            supportsDeveloperRole: false,
            supportsStrictMode: false,
            supportsLongCacheRetention: false,
            supportsMaxOutputTokens: true,
            promptCacheKeyMode: 'auto',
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
        text,
        toolChoice,
        onProviderStreamEvent,
        ...streamOptions
      } = options;

      const samplingParams = {};
      let resolvedReasoningEffort = reasoningEffort;
      let resolvedToolChoice = toolChoice;
      const isChatCompletions = model?.api === 'openai-completions';

      if (isChatCompletions) {
        if (thinking?.type === 'disabled') {
          resolvedReasoningEffort = undefined;
          samplingParams.thinking = { type: 'disabled' };
        } else if (thinking?.type === 'enabled') {
          samplingParams.thinking = { type: 'enabled' };
          if (resolvedReasoningEffort === 'none') {
            resolvedReasoningEffort = undefined;
          }
        } else if (isObject(reasoning)) {
          if (reasoning.effort === 'none') {
            resolvedReasoningEffort = undefined;
            samplingParams.thinking = { type: 'disabled' };
          } else if (typeof reasoning.effort === 'string') {
            resolvedReasoningEffort = reasoning.effort;
          }
        } else if (typeof reasoning === 'string' && resolvedReasoningEffort === undefined) {
          if (reasoning === 'none') {
            samplingParams.thinking = { type: 'disabled' };
          } else {
            resolvedReasoningEffort = reasoning;
          }
        }
        if (resolvedReasoningEffort === 'none') {
          resolvedReasoningEffort = undefined;
          samplingParams.thinking = { type: 'disabled' };
        }

        if (isObject(text?.format)) {
          if (text.format.type === 'json_schema') {
            samplingParams.response_format = {
              type: 'json_schema',
              json_schema: {
                name: text.format.name,
                schema: text.format.schema,
                ...(text.format.strict !== undefined ? { strict: text.format.strict } : {}),
                ...(text.format.description !== undefined ? { description: text.format.description } : {}),
              },
            };
          } else if (text.format.type === 'json_object' || text.format.type === 'text') {
            samplingParams.response_format = { type: text.format.type };
          }
        }

        if (isObject(resolvedToolChoice) && resolvedToolChoice.type === 'function' && typeof resolvedToolChoice.name === 'string') {
          resolvedToolChoice = { type: 'function', function: { name: resolvedToolChoice.name } };
        }
      } else {
        if (thinking?.type === 'disabled') {
          resolvedReasoningEffort = undefined;
          samplingParams.reasoning = { effort: 'none' };
        } else if (isObject(reasoning)) {
          resolvedReasoningEffort = undefined;
          samplingParams.reasoning = reasoning;
        } else if (typeof reasoning === 'string' && resolvedReasoningEffort === undefined) {
          resolvedReasoningEffort = reasoning;
        } else if (thinking?.type === 'enabled' && resolvedReasoningEffort === undefined) {
          resolvedReasoningEffort = 'medium';
        }

        if (text !== undefined) {
          samplingParams.text = text;
        }
      }

      if (enablePromptCaching || requestCacheKey === cacheKey) {
        samplingParams.prompt_cache_key = cacheKey;
      }

      return models.stream(model, context, {
        ...streamOptions,
        toolChoice: resolvedToolChoice,
        fetch,
        maxRetries,
        cacheRetention: 'none',
        reasoningEffort: resolvedReasoningEffort,
        samplingParams,
        maxTokens: options.maxTokens ?? 32768,
        onProviderStreamEvent,
      });
    },
  };
}

export function completionTools(body) {
  if (body.tools !== undefined && !Array.isArray(body.tools)) return null;
  const tools = (body.tools ?? []).map(entry => {
    const tool = entry?.type === 'function' && isObject(entry.function) ? entry.function : entry;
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
    // OpenAI Responses API uses flat { type: 'function', name }
    toolChoice = { type: 'function', name };
  } else {
    if (toolChoice === 'any') toolChoice = 'required';
    if (toolChoice !== undefined && !['auto', 'none', 'required'].includes(toolChoice)) return null;
    if (!tools.length && toolChoice === 'required') return null;
  }
  return { tools, toolChoice };
}

/**
 * 校验并归一化 OpenAI Responses 结构化输出配置（`text.format` 或兼容 `response_format`）。
 */
export function completionTextFormat(body) {
  const rawText = body.text;
  const rawRespFormat = body.response_format;
  if (rawText !== undefined && rawRespFormat !== undefined) return null;
  if (rawText === undefined && rawRespFormat === undefined) return undefined;

  let format;
  let verbosity;

  if (rawText !== undefined) {
    if (!isObject(rawText)) return null;
    const allowedTextKeys = new Set(['format', 'verbosity']);
    if (Object.keys(rawText).some(k => !allowedTextKeys.has(k))) return null;
    if (rawText.verbosity !== undefined && !['low', 'medium', 'high'].includes(rawText.verbosity)) return null;
    verbosity = rawText.verbosity;
    if (rawText.format !== undefined) {
      if (!isObject(rawText.format)) return null;
      format = rawText.format;
    }
  } else if (rawRespFormat !== undefined) {
    if (!isObject(rawRespFormat)) return null;
    if (rawRespFormat.type === 'json_object' || rawRespFormat.type === 'text') {
      format = { type: rawRespFormat.type };
    } else if (rawRespFormat.type === 'json_schema' && isObject(rawRespFormat.json_schema)) {
      const js = rawRespFormat.json_schema;
      format = {
        type: 'json_schema',
        name: js.name,
        schema: js.schema,
        ...(js.strict !== undefined ? { strict: js.strict } : {}),
        ...(js.description !== undefined ? { description: js.description } : {}),
      };
    } else {
      return null;
    }
  }

  if (format !== undefined) {
    if (format.type === 'text' || format.type === 'json_object') {
      format = { type: format.type };
    } else if (format.type === 'json_schema') {
      if (typeof format.name !== 'string' || !/^[\w-]{1,64}$/.test(format.name) || !isObject(format.schema)) {
        return null;
      }
      if (format.strict !== undefined && typeof format.strict !== 'boolean') return null;
      if (format.description !== undefined && typeof format.description !== 'string') return null;
      format = {
        type: 'json_schema',
        name: format.name,
        schema: format.schema,
        ...(format.strict !== undefined ? { strict: format.strict } : {}),
        ...(format.description !== undefined ? { description: format.description } : {}),
      };
    } else {
      return null;
    }
  }

  const out = {};
  if (format !== undefined) out.format = format;
  if (verbosity !== undefined) out.verbosity = verbosity;
  return Object.keys(out).length ? out : undefined;
}

function extractItemText(content) {
  if (typeof content === 'string') return content;
  if (!Array.isArray(content) || content.length === 0) return null;
  const parts = [];
  for (const part of content) {
    if (!isObject(part)) return null;
    if (!['input_text', 'text'].includes(part.type) || typeof part.text !== 'string') return null;
    parts.push(part.text);
  }
  return parts.join('\n');
}

/**
 * 归一化 OpenAI Responses 结构化输入（`instructions` + `input`）与兼容 `messages` 输入。
 */
export function normalizeCompletionInput(body) {
  const hasInput = body.input !== undefined;
  const hasMessages = body.messages !== undefined;
  if (hasInput && hasMessages) return null;
  if (!hasInput && !hasMessages) return null;

  if (body.instructions !== undefined && typeof body.instructions !== 'string') return null;
  if (body.system !== undefined && typeof body.system !== 'string') return null;

  const systemParts = [];
  const baseInstructions = body.instructions ?? body.system;
  if (typeof baseInstructions === 'string' && baseInstructions.length > 0) {
    systemParts.push(baseInstructions);
  }

  const userMessages = [];

  if (hasInput) {
    if (typeof body.input === 'string') {
      if (body.input.length === 0) return null;
      userMessages.push({ role: 'user', content: body.input, timestamp: 0 });
    } else if (Array.isArray(body.input) && body.input.length > 0) {
      for (const item of body.input) {
        if (!isObject(item) || !['system', 'developer', 'user'].includes(item.role)) return null;
        const text = extractItemText(item.content);
        if (text === null) return null;
        if (item.role === 'user') {
          userMessages.push({ role: 'user', content: text, timestamp: 0 });
        } else if (text.length > 0) {
          systemParts.push(text);
        }
      }
    } else {
      return null;
    }
  } else {
    if (!Array.isArray(body.messages) || body.messages.length === 0) return null;
    for (let index = 0; index < body.messages.length; index += 1) {
      const message = body.messages[index];
      if (!isObject(message) || typeof message.content !== 'string') return null;
      if (message.role === 'system' && index === 0) {
        if (message.content.length > 0) systemParts.push(message.content);
      } else if (message.role === 'user') {
        userMessages.push({ role: 'user', content: message.content, timestamp: 0 });
      } else {
        return null;
      }
    }
  }

  if (userMessages.length === 0) return null;
  return {
    systemPrompt: systemParts.length ? systemParts.join('\n\n') : undefined,
    messages: userMessages,
  };
}

function usageTotals(usage, raw) {
  const billing = raw?.billing_usage?.openai_usage;
  const cacheReadTokens = raw?.input_tokens_details?.cached_tokens
    ?? raw?.cache_read_input_tokens
    ?? raw?.prompt_cache_hit_tokens
    ?? raw?.prompt_tokens_details?.cached_tokens
    ?? billing?.prompt_tokens_details?.cached_tokens
    ?? raw?.cached_tokens
    ?? usage.cacheRead
    ?? 0;
  const cacheCreationTokens = raw?.input_tokens_details?.cache_write_tokens
    ?? raw?.cache_creation_input_tokens
    ?? raw?.prompt_tokens_details?.cache_write_tokens
    ?? billing?.prompt_tokens_details?.cache_write_tokens
    ?? usage.cacheWrite
    ?? 0;
  // OpenAI Responses 的 raw.input_tokens 已包含 cached_tokens，绝不重复叠加
  const inputTokens = raw?.input_tokens
    ?? raw?.prompt_tokens
    ?? billing?.prompt_tokens
    ?? (usage.input + usage.cacheRead + usage.cacheWrite);
  const outputTokens = raw?.output_tokens ?? raw?.completion_tokens ?? billing?.completion_tokens ?? usage.output ?? 0;
  const reasoningTokens = raw?.output_tokens_details?.reasoning_tokens
    ?? raw?.completion_tokens_details?.reasoning_tokens
    ?? raw?.reasoning_tokens
    ?? usage.reasoning
    ?? 0;
  const totalTokens = raw?.total_tokens ?? (inputTokens + outputTokens);
  return {
    inputTokens,
    outputTokens,
    reasoningTokens,
    cacheReadTokens,
    cacheCreationTokens,
    totalTokens,
    cacheMissTokens: raw?.prompt_cache_miss_tokens ?? 0,
  };
}

export async function complete(
  gateway,
  body,
  { tools, toolChoice, text, normalizedInput },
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
  let emittedTextDelta = false;
  let emittedReasoningDelta = false;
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

  const resolvedInput = normalizedInput ?? normalizeCompletionInput(body);
  const maxTokens = body.max_output_tokens ?? body.max_tokens;
  const watchdog = createIdleWatchdog(idleTimeoutMs, signal);
  let result;
  try {
    result = await gateway.stream(gateway.model(body.model), {
      systemPrompt: resolvedInput.systemPrompt,
      messages: resolvedInput.messages,
      tools,
    }, {
      signal: watchdog.signal,
      maxTokens,
      temperature: body.temperature ?? 0.1,
      toolChoice,
      text,
      requestCacheKey: body.prompt_cache_key,
      thinking: body.thinking,
      reasoningEffort: body.reasoning_effort,
      reasoning: body.reasoning,
      onProviderStreamEvent: event => {
        seenProviderFrame = true;
        if (!event || typeof event !== 'object') return;

        if (Array.isArray(event.choices)) {
          const choice = event.choices[0];
          if (isObject(event.usage)) {
            rawUsage = event.usage;
          } else if (isObject(choice?.usage)) {
            rawUsage = choice.usage;
          }

          const delta = choice?.delta;
          if (isObject(delta)) {
            if (Array.isArray(delta.tool_calls)) {
              for (const tc of delta.tool_calls) {
                if (isObject(tc) && typeof tc.id === 'string' && tc.id.length > 0) {
                  const tcIdx = Number.isSafeInteger(tc.index) ? tc.index : indices.size;
                  if (!indices.has(tc.id)) indices.set(tc.id, tcIdx);
                }
              }
            }

            const active = hasContentActivity(delta);
            if (active) {
              if (firstContentAt === null) firstContentAt = Date.now();
              watchdog.touch();
            }

            const thinkingDelta = extractThinking(delta);
            if (thinkingDelta.length > 0) {
              emittedReasoningDelta = true;
              reasoningParts.push(thinkingDelta);
              onEvent?.('reasoning', { delta: thinkingDelta });
            }

            if (typeof delta.content === 'string' && delta.content.length > 0) {
              emittedTextDelta = true;
              thinkTagSplitter.push(delta.content);
            }

            if (hasToolCallActivity(delta.tool_calls)) {
              onEvent?.('tool_call', { active: true });
            }
          }
          return;
        }

        if ((event.type === 'response.completed' || event.type === 'response.incomplete') && event.response?.usage) {
          rawUsage = event.response.usage;
        }
        if (event.type === 'response.output_item.added' && event.item?.type === 'function_call') {
          const outIdx = Number.isSafeInteger(event.output_index) ? event.output_index : indices.size;
          if (event.item.call_id) {
            indices.set(event.item.call_id, outIdx);
            if (event.item.id) indices.set(`${event.item.call_id}|${event.item.id}`, outIdx);
          }
        }

        const active = hasProviderEventActivity(event);
        if (active) {
          if (firstContentAt === null) firstContentAt = Date.now();
          watchdog.touch();
        }

        if (event.type === 'response.reasoning_summary_text.delta' || event.type === 'response.reasoning_text.delta') {
          if (typeof event.delta === 'string' && event.delta.length > 0) {
            emittedReasoningDelta = true;
            reasoningParts.push(event.delta);
            onEvent?.('reasoning', { delta: event.delta });
          }
        } else if (event.type === 'response.reasoning_summary_part.done') {
          if (emittedReasoningDelta) {
            reasoningParts.push('\n\n');
            onEvent?.('reasoning', { delta: '\n\n' });
          }
        } else if (event.type === 'response.output_text.delta' || event.type === 'response.refusal.delta') {
          if (typeof event.delta === 'string' && event.delta.length > 0) {
            emittedTextDelta = true;
            thinkTagSplitter.push(event.delta);
          }
        } else if (
          event.type === 'response.function_call_arguments.delta'
          || (event.type === 'response.output_item.added' && event.item?.type === 'function_call')
        ) {
          if (active) onEvent?.('tool_call', { active: true });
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

  // 若上游在 output_item.done 才汇总正文/推理（未逐帧吐 delta），从最终 blocks 兜底补齐
  if (!seenProviderFrame || (!emittedTextDelta && !emittedReasoningDelta)) {
    for (const block of result.content) {
      if (block.type === 'thinking' && typeof block.thinking === 'string' && block.thinking && !emittedReasoningDelta) {
        reasoningParts.push(block.thinking);
      } else if (block.type === 'text' && typeof block.text === 'string' && block.text && !emittedTextDelta) {
        const split = splitReasoningAndContent(block.text);
        if (split.reasoning && !emittedReasoningDelta) reasoningParts.push(split.reasoning);
        if (split.content) contentParts.push(split.content);
      }
    }
  }

  const first = result.content.filter(block => block.type === 'toolCall' && !block.argumentsError
    && isObject(block.arguments) && tools.some(tool => tool.name === block.name))
    .sort((left, right) => {
      const leftIdx = indices.get(left.id) ?? indices.get(left.id.split('|')[0]) ?? Infinity;
      const rightIdx = indices.get(right.id) ?? indices.get(right.id.split('|')[0]) ?? Infinity;
      return leftIdx - rightIdx;
    })[0];

  const cleanToolId = first ? (first.id.includes('|') ? first.id.split('|')[0] : first.id) : null;

  return {
    model: body.model,
    content: contentParts.join(''),
    reasoning: reasoningParts.join(''),
    stopReason: result.stopReason,
    toolUse: first ? { id: cleanToolId, name: first.name, input: first.arguments } : null,
    usage: usageTotals(result.usage, rawUsage),
    rawUsage: rawUsage ?? null,
    timing,
  };
}
