export const PI_AI_NATIVE_REASONING_FIELDS = ['reasoning_content', 'reasoning', 'reasoning_text'];

function extractThinking(record) {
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

export function splitVisibleText(rawText) {
  if (typeof rawText !== 'string' || !rawText) return '';
  let visible = '';
  let cursor = 0;
  let inThink = false;
  while (cursor < rawText.length) {
    const tag = inThink ? '</think>' : '<think>';
    const index = rawText.toLowerCase().indexOf(tag, cursor);
    if (index === -1) {
      if (!inThink) visible += rawText.slice(cursor);
      break;
    }
    if (!inThink) visible += rawText.slice(cursor, index);
    cursor = index + tag.length;
    inThink = !inThink;
  }
  return visible;
}
