import { openAICompletionsApi } from '@earendil-works/pi-ai/api/openai-completions.lazy';
import { createModels, createProvider } from '@earendil-works/pi-ai/models';
import { splitVisibleText } from './thinking.mjs';

export const STRATEGIC_MODEL = 'qwen4-max';
export const FAST_MODEL = 'deepseek-v4.1-flash';

const provider = 'goldbot-gateway';
const cacheKey = 'gold-analysis';
const reasoningModel = model => /kimi|moonshot|qwen/i.test(model);
export const isObject = value => value !== null && typeof value === 'object' && !Array.isArray(value);

export function createGateway({ baseUrl, apiKey, modelIds, fetch, maxRetries, enablePromptCaching }) {
  const models = createModels({ identity: { attribution: null } });
  models.setProvider(createProvider({
    id: provider,
    auth: { apiKey: { name: 'Gateway key', resolve: async () => ({ auth: { apiKey } }) } },
    api: openAICompletionsApi(),
    models: Array.from(modelIds, id => ({
      id, name: id, api: 'openai-completions', provider, baseUrl,
      input: ['text'], reasoning: reasoningModel(id), contextWindow: 128000, maxTokens: 32768,
      cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
      compat: {
        maxTokensField: 'max_tokens', supportsDeveloperRole: false, supportsStrictMode: false,
        supportsStore: false, supportsFinishReason: true, supportsReasoningEffort: true,
        requiresReasoningContentOnAssistantMessages: reasoningModel(id),
      },
    })),
  }));

  return {
    model: id => models.getModel(provider, id),
    stream(model, context, options = {}) {
      const { requestCacheKey, onProviderStreamEvent, ...streamOptions } = options;
      const samplingParams = {};
      if (reasoningModel(model.id)) {
        samplingParams.thinking = { type: 'enabled' };
        samplingParams.reasoning_effort = 'max';
        if (enablePromptCaching || requestCacheKey === cacheKey) samplingParams.prompt_cache_key = cacheKey;
      } else if (/deepseek/i.test(model.id)) {
        samplingParams.thinking = { type: 'disabled' };
        samplingParams.reasoning_effort = 'max';
      }
      return models.stream(model, context, {
        ...streamOptions, fetch, maxRetries, cacheRetention: 'none', samplingParams,
        maxTokens: reasoningModel(model.id) ? 32768 : options.maxTokens ?? 16384,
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

export async function complete(gateway, body, { tools, toolChoice }, signal) {
  const indices = new Map();
  let rawUsage;
  const result = await gateway.stream(gateway.model(body.model), {
    systemPrompt: body.messages[0]?.role === 'system' ? body.messages[0].content : body.system,
    messages: body.messages.filter(message => message.role === 'user').map(message => ({ ...message, timestamp: 0 })),
    tools,
  }, {
    signal, maxTokens: body.max_tokens, temperature: body.temperature ?? 0.1, toolChoice,
    requestCacheKey: body.prompt_cache_key,
    onProviderStreamEvent: frame => {
      const choice = frame?.choices?.[0];
      rawUsage = frame?.usage ?? choice?.usage ?? rawUsage;
      for (const [pos, call] of (choice?.delta?.tool_calls ?? []).entries()) {
        if (call.id) indices.set(call.id, Number.isSafeInteger(call.index) ? call.index : pos);
      }
    },
  }).result();
  if (signal.aborted) return { stopReason: 'aborted' };
  if (!['stop', 'toolUse'].includes(result.stopReason)) return { stopReason: result.stopReason };

  const first = result.content.filter(block => block.type === 'toolCall' && !block.argumentsError
    && isObject(block.arguments) && tools.some(tool => tool.name === block.name))
    .sort((left, right) => (indices.get(left.id) ?? Infinity) - (indices.get(right.id) ?? Infinity))[0];
  const text = result.content.filter(block => block.type === 'text').map(block => block.text).join('');
  return {
    model: body.model, content: splitVisibleText(text), stopReason: result.stopReason,
    toolUse: first ? { id: first.id, name: first.name, input: first.arguments } : null,
    usage: usageTotals(result.usage, rawUsage), rawUsage: rawUsage ?? null,
  };
}
