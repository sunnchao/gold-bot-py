export const PI_AI_NATIVE_REASONING_FIELDS = ['reasoning_content', 'reasoning', 'reasoning_text'];

export function extractThinking(record) {
  if (!record || typeof record !== 'object') return '';
  for (const key of PI_AI_NATIVE_REASONING_FIELDS) {
    if (typeof record[key] === 'string' && record[key]) return record[key];
  }
  if (Array.isArray(record.reasoning_details)) {
    return record.reasoning_details
      .filter(detail => detail && typeof detail === 'object')
      .map(detail => detail.text ?? detail.summary ?? detail.thinking ?? '')
      .filter(value => typeof value === 'string')
      .join('');
  }
  return '';
}

export function normalizeMessage(message) {
  const blocks = [];
  const thinking = extractThinking(message);
  if (thinking) blocks.push({ type: 'thinking', thinking });
  if (typeof message?.content === 'string' && message.content) {
    blocks.push({ type: 'text', text: message.content });
  }
  for (const call of message?.tool_calls ?? []) {
    const raw = call?.function?.arguments;
    let arguments_ = {};
    let argumentsError;
    try {
      const parsed = typeof raw === 'string' ? JSON.parse(raw) : raw;
      if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) arguments_ = parsed;
      else argumentsError = 'invalid_arguments';
    } catch {
      argumentsError = 'invalid_json';
    }
    blocks.push({
      type: 'toolCall',
      id: typeof call?.id === 'string' ? call.id : '',
      name: call?.function?.name ?? '',
      arguments: arguments_,
      ...(argumentsError ? { argumentsError } : {}),
    });
  }
  return blocks;
}

export function mapFinishReason(reason, hasToolCalls) {
  if (reason === 'length') return 'length';
  if (reason === 'stop' || reason === 'tool_calls' || reason == null) return hasToolCalls ? 'toolUse' : 'stop';
  return 'error';
}

export function cacheUsage(usage) {
  if (!usage || typeof usage !== 'object') return null;
  const nested = usage.billing_usage?.openai_usage;
  const safe = value => Number.isSafeInteger(value) && value >= 0 ? value : undefined;
  const inputTokens = safe(usage.prompt_tokens) ?? safe(usage.input_tokens) ?? safe(nested?.prompt_tokens);
  if (inputTokens === undefined) return null;
  const hitTokens = safe(usage.prompt_cache_hit_tokens)
    ?? safe(usage.prompt_tokens_details?.cached_tokens)
    ?? safe(nested?.prompt_tokens_details?.cached_tokens)
    ?? safe(usage.cached_tokens);
  return {
    inputTokens,
    readTokens: safe(usage.cache_read_input_tokens) ?? hitTokens ?? 0,
    hitTokens: hitTokens ?? safe(usage.cache_read_input_tokens) ?? 0,
    creationTokens: safe(usage.cache_creation_input_tokens)
      ?? safe(usage.prompt_tokens_details?.cache_write_tokens) ?? 0,
    missTokens: safe(usage.prompt_cache_miss_tokens) ?? 0,
  };
}

export function firstValidTool(blocks, indices) {
  return blocks
    .filter(block => block.type === 'toolCall' && !block.argumentsError)
    .map((block, order) => ({ block, index: indices.get(block.id) ?? order }))
    .sort((left, right) => left.index - right.index)[0]?.block ?? null;
}

function trailingTagPrefixLength(lowerBuffer, tag) {
  const maxCheck = Math.min(lowerBuffer.length, tag.length - 1);
  for (let len = maxCheck; len >= 1; len -= 1) {
    if (lowerBuffer.endsWith(tag.slice(0, len))) return len;
  }
  return 0;
}

export function createThinkTagSplitter({ onReasoning, onContent } = {}) {
  let buffer = '';
  let inThink = false;

  const emit = text => {
    if (!text) return;
    if (inThink) onReasoning?.(text);
    else onContent?.(text);
  };

  return {
    push(chunk) {
      if (typeof chunk !== 'string' || !chunk) return;
      buffer += chunk;
      while (buffer.length > 0) {
        const tag = inThink ? '</think>' : '<think>';
        const lower = buffer.toLowerCase();
        const index = lower.indexOf(tag);
        if (index !== -1) {
          if (index > 0) emit(buffer.slice(0, index));
          buffer = buffer.slice(index + tag.length);
          inThink = !inThink;
          continue;
        }
        const holdLen = trailingTagPrefixLength(lower, tag);
        const safeLen = buffer.length - holdLen;
        if (safeLen > 0) {
          emit(buffer.slice(0, safeLen));
          buffer = buffer.slice(safeLen);
        }
        break;
      }
    },
    flush() {
      if (buffer.length > 0) {
        emit(buffer);
        buffer = '';
      }
    },
  };
}

export function splitReasoningAndContent(rawText) {
  if (typeof rawText !== 'string' || !rawText) return { reasoning: '', content: '' };
  const reasoningParts = [];
  const contentParts = [];
  const splitter = createThinkTagSplitter({
    onReasoning: delta => reasoningParts.push(delta),
    onContent: delta => contentParts.push(delta),
  });
  splitter.push(rawText);
  splitter.flush();
  return {
    reasoning: reasoningParts.join(''),
    content: contentParts.join(''),
  };
}

export function splitVisibleText(rawText) {
  return splitReasoningAndContent(rawText).content;
}
