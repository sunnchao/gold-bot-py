import { createServer } from 'node:http';
import { pathToFileURL } from 'node:url';
import { complete, completionTools, createGateway, FAST_MODEL, isObject, STRATEGIC_MODEL } from './completion.mjs';
import { strategic, validStrategicRequest } from './strategic.mjs';

const maxBodyBytes = 2 * 1024 * 1024;
const maxTimerMs = 2 ** 31 - 1;
const allowedCompletionFields = new Set([
  'model', 'messages', 'tools', 'tool_choice', 'toolChoice', 'max_tokens', 'temperature',
  'prompt_cache_key', 'reasoning_effort', 'thinking', 'system', 'stream',
]);

function send(response, status, value) {
  if (!response.destroyed && !response.writableEnded) {
    response.writeHead(status, { 'content-type': 'application/json', 'cache-control': 'no-store' });
    response.end(JSON.stringify(value));
  }
}

async function readBody(request) {
  const chunks = [];
  let length = 0;
  for await (const chunk of request) {
    length += chunk.length;
    if (length > maxBodyBytes) return null;
    chunks.push(chunk);
  }
  try {
    return JSON.parse(Buffer.concat(chunks).toString('utf8'));
  } catch {
    return undefined;
  }
}

function completionRequest(body, modelIds, timeoutMs, maxRetries) {
  if (!isObject(body) || Object.keys(body).some(key => !allowedCompletionFields.has(key))
    || !modelIds.has(body.model) || !Array.isArray(body.messages) || !body.messages.length
    || !body.messages.some(message => message?.role === 'user')
    || body.messages.some((message, index) => !isObject(message) || typeof message.content !== 'string'
      || (message.role !== 'user' && !(index === 0 && message.role === 'system')))
    || !Number.isFinite(body.temperature ?? 0.1) || (body.temperature ?? 0.1) < 0 || (body.temperature ?? 0.1) > 2
    || (body.max_tokens !== undefined && (!Number.isSafeInteger(body.max_tokens) || body.max_tokens < 1 || body.max_tokens > 32768))
    || body.stream !== undefined && typeof body.stream !== 'boolean'
    || body.prompt_cache_key !== undefined && body.prompt_cache_key !== 'gold-analysis'
    || body.reasoning_effort !== undefined && !['minimal', 'low', 'medium', 'high', 'max'].includes(body.reasoning_effort)
    || body.thinking !== undefined && (!isObject(body.thinking) || Object.keys(body.thinking).length !== 1
      || !['enabled', 'disabled'].includes(body.thinking.type))) return null;
  const resolvedTools = completionTools({ ...body, tool_choice: body.tool_choice ?? body.toolChoice });
  if (!resolvedTools || !resolvedTools.tools.length && (body.tool_choice ?? body.toolChoice) !== undefined) return null;
  return { tools: resolvedTools.tools, toolChoice: resolvedTools.toolChoice };
}

export function createPiServer({
  baseUrl,
  apiKey,
  modelIds = [STRATEGIC_MODEL, FAST_MODEL],
  callbackBaseUrl = 'http://backend:8000',
  sharedSecret,
  callbackFetch = globalThis.fetch,
  enablePromptCaching = false,
  maxTimeoutMs = 120000,
  maxRetries = 2,
  maxTurns = 8,
  completionTimeoutMs = 15000,
  strategicTimeoutMs = 8 * 60 * 1000,
  maxInFlight = 8,
  fetch,
  host = '0.0.0.0',
} = {}) {
  const target = new URL(baseUrl);
  const callback = new URL(callbackBaseUrl);
  if (!['http:', 'https:'].includes(target.protocol) || target.username || target.password || target.search || target.hash) {
    throw new Error('LLM_BASE_URL must be an HTTP(S) URL without credentials, query or fragment');
  }
  if (!['http:', 'https:'].includes(callback.protocol) || callback.username || callback.password
    || callback.search || callback.hash || callback.origin !== 'http://backend:8000' && callback.hostname === 'localhost') {
    throw new Error('PI_CALLBACK_BASE_URL must be a valid internal HTTP(S) URL');
  }
  if (typeof apiKey !== 'string' || !apiKey.trim()) throw new Error('LLM_API_KEY is required');
  if (typeof sharedSecret !== 'string' || sharedSecret.length < 32 || sharedSecret.length > 256) {
    throw new Error('PI_RUNTIME_SHARED_SECRET must contain 32 to 256 characters');
  }
  if (![maxTimeoutMs, completionTimeoutMs, strategicTimeoutMs, maxRetries, maxTurns, maxInFlight]
    .every(Number.isSafeInteger)
    || maxTimeoutMs < 1 || maxTimeoutMs > maxTimerMs || completionTimeoutMs < 1
    || completionTimeoutMs > maxTimeoutMs || strategicTimeoutMs < 1 || strategicTimeoutMs > maxTimerMs
    || maxRetries < 0 || maxRetries > 5 || maxTurns < 1 || maxTurns > 12
    || maxInFlight < 1 || maxInFlight > 32) {
    throw new Error('Invalid timeout, turn, retry or concurrency configuration');
  }
  const allowedModels = new Set(modelIds.map(value => value.trim()).filter(Boolean));
  if (![STRATEGIC_MODEL, FAST_MODEL].every(model => allowedModels.has(model))) {
    throw new Error('Both strategic and specialist models must be configured');
  }

  const gateway = createGateway({ baseUrl: target.href.replace(/\/$/, ''), apiKey, modelIds: [...allowedModels],
    fetch, maxRetries, enablePromptCaching });
  let inFlight = 0;
  // 并发上限：战略(1)+补跑巡检+专家/快速调用会叠加，4 会让突发请求直接 503 busy。
  const maximumInFlight = maxInFlight;
  const server = createServer({ headersTimeout: 10000, requestTimeout: 15000 }, async (request, response) => {
    if (request.method === 'GET' && request.url === '/healthz') return send(response, 200, { status: 'ok' });
    if (request.method !== 'POST' || !['/v1/complete', '/v1/agent/strategic'].includes(request.url)) {
      request.resume();
      return send(response, 404, { error: 'not_found' });
    }
    if (inFlight >= maximumInFlight) {
      request.resume();
      return send(response, 503, { error: 'busy' });
    }
    inFlight += 1;
    const disconnect = new AbortController();
    response.once('close', () => { if (!response.writableFinished) disconnect.abort(); });
    let deadline;
    try {
      const body = await readBody(request);
      if (body === null) return send(response, 413, { error: 'body_too_large' });
      if (body === undefined) return send(response, 400, { error: 'invalid_json' });
      if (disconnect.signal.aborted) return;
      if (request.url === '/v1/complete') {
        const parsed = completionRequest(body, allowedModels, maxTimeoutMs, maxRetries);
        if (!parsed) return send(response, 400, { error: 'invalid_completion_request' });
        deadline = AbortSignal.timeout(Math.min(completionTimeoutMs, maxTimeoutMs));
        const signal = AbortSignal.any([disconnect.signal, deadline]);
        const result = await complete(gateway, body, parsed, signal);
        if (disconnect.signal.aborted) return;
        if (deadline.aborted || result.stopReason === 'aborted') return send(response, 504, { error: 'deadline_exceeded' });
        if (result.stopReason === 'stop' || result.stopReason === 'toolUse') return send(response, 200, result);
        return send(response, 502, { error: 'upstream_completion_failed', stopReason: result.stopReason });
      }
      if (!validStrategicRequest(body)) return send(response, 400, { error: 'invalid_strategic_request' });
      if (body.model !== undefined || body.tools !== undefined || body.messages !== undefined
        || body.callbackBaseUrl !== undefined || body.systemPrompt !== undefined) {
        return send(response, 400, { error: 'invalid_strategic_request' });
      }
      deadline = AbortSignal.timeout(strategicTimeoutMs);
      const result = await strategic(gateway, body,
        { callbackBaseUrl: callback.href, sharedSecret, callbackFetch, maxTurns },
        AbortSignal.any([disconnect.signal, deadline]));
      if (disconnect.signal.aborted) return;
      if (deadline.aborted || result.stopReason === 'aborted') return send(response, 504, { error: 'deadline_exceeded' });
      if (result.stopReason === 'error') return send(response, 502, { error: 'strategic_agent_failed' });
      if (!result.plan) return send(response, 422, { error: 'strategy_not_submitted' });
      return send(response, 200, { plan: result.plan, terminate: true });
    } catch {
      if (!disconnect.signal.aborted) send(response, deadline?.aborted ? 504 : 502,
        { error: deadline?.aborted ? 'deadline_exceeded' : 'upstream_completion_failed' });
    } finally {
      inFlight -= 1;
    }
  });
  server.listenInternal = port => server.listen(port, host);
  return server;
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const env = process.env;
  const server = createPiServer({
    baseUrl: env.LLM_BASE_URL || 'https://api.openai.com/v1',
    apiKey: env.LLM_API_KEY,
    modelIds: [
      STRATEGIC_MODEL,
      FAST_MODEL,
      env.LLM_MODEL,
      env.LLM_TRADE_MODEL,
      env.LLM_SPECIALIST_MODEL,
      env.LLM_FALLBACK_MODEL,
    ].filter(Boolean),
    callbackBaseUrl: env.PI_CALLBACK_BASE_URL || 'http://backend:8000',
    sharedSecret: env.PI_RUNTIME_SHARED_SECRET,
    enablePromptCaching: env.LLM_ENABLE_PROMPT_CACHING === 'true',
    maxTimeoutMs: env.LLM_TIMEOUT ? Number(env.LLM_TIMEOUT) : 120000,
    maxRetries: env.LLM_MAX_RETRIES !== undefined && env.LLM_MAX_RETRIES !== '' ? Number(env.LLM_MAX_RETRIES) : 2,
    maxTurns: env.PI_STRATEGIC_MAX_TURNS ? Number(env.PI_STRATEGIC_MAX_TURNS) : 8,
    completionTimeoutMs: env.PI_COMPLETION_TIMEOUT_MS ? Number(env.PI_COMPLETION_TIMEOUT_MS) : 15000,
    strategicTimeoutMs: env.PI_STRATEGIC_TIMEOUT_MS ? Number(env.PI_STRATEGIC_TIMEOUT_MS) : 8 * 60 * 1000,
    maxInFlight: env.PI_RUNTIME_MAX_INFLIGHT ? Number(env.PI_RUNTIME_MAX_INFLIGHT) : 8,
    host: env.PI_RUNTIME_HOST || '0.0.0.0',
  });
  server.listenInternal(Number(env.PI_RUNTIME_PORT || 3000));
}
