import { createServer } from 'node:http';
import { pathToFileURL } from 'node:url';
import {
  complete,
  completionTextFormat,
  completionTools,
  createGateway,
  DEFAULT_IDLE_TIMEOUT_MS,
  FAST_MODEL,
  isObject,
  normalizeCompletionInput,
  STRATEGIC_MODEL,
} from './completion.mjs';
import { strategic, validStrategicRequest } from './strategic.mjs';

const maxBodyBytes = 2 * 1024 * 1024;
const maxTimerMs = 2 ** 31 - 1;
const allowedCompletionFields = new Set([
  'model', 'messages', 'instructions', 'input', 'tools', 'tool_choice', 'toolChoice',
  'text', 'response_format', 'max_tokens', 'max_output_tokens', 'temperature',
  'prompt_cache_key', 'reasoning', 'reasoning_effort', 'thinking', 'system', 'stream',
]);

function createDefaultLogger() {
  return (level, event, fields = {}) => {
    const entry = JSON.stringify({ ts: new Date().toISOString(), level, event, ...fields });
    const stream = level === 'error' || level === 'warn' ? process.stderr : process.stdout;
    stream.write(`${entry}\n`);
  };
}

function send(response, status, value) {
  if (!response.destroyed && !response.writableEnded) {
    response.writeHead(status, { 'content-type': 'application/json', 'cache-control': 'no-store' });
    response.end(JSON.stringify(value));
  }
}

function startSse(response) {
  if (!response.destroyed && !response.writableEnded) {
    response.socket?.setTimeout?.(0);
    response.writeHead(200, {
      'content-type': 'text/event-stream; charset=utf-8',
      'cache-control': 'no-cache, no-store',
      connection: 'keep-alive',
      'x-accel-buffering': 'no',
    });
    response.flushHeaders?.();
  }
}

function sendSseEvent(response, eventName, value) {
  if (!response.destroyed && !response.writableEnded) {
    response.write(`event: ${eventName}\ndata: ${JSON.stringify(value)}\n\n`);
  }
}

function endSse(response) {
  if (!response.destroyed && !response.writableEnded) {
    response.end();
  }
}

function parseOptionalInt(value) {
  if (value === undefined || value === null || String(value).trim() === '') return undefined;
  return Number(value);
}

function parseCsvList(value) {
  if (typeof value !== 'string') return [];
  return value.split(',').map(item => item.trim()).filter(Boolean);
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

function validReasoningParam(reasoning) {
  if (reasoning === undefined) return true;
  if (!isObject(reasoning)) return false;
  const allowedKeys = new Set(['effort', 'summary']);
  if (Object.keys(reasoning).some(k => !allowedKeys.has(k))) return false;
  if (reasoning.effort !== undefined && !['none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max'].includes(reasoning.effort)) {
    return false;
  }
  if (reasoning.summary !== undefined && !['auto', 'concise', 'detailed'].includes(reasoning.summary)) {
    return false;
  }
  return Object.keys(reasoning).length > 0;
}

function completionRequest(body, modelIds) {
  const maxTokens = body.max_output_tokens ?? body.max_tokens;
  if (!isObject(body) || Object.keys(body).some(key => !allowedCompletionFields.has(key))
    || !modelIds.has(body.model)
    || !Number.isFinite(body.temperature ?? 0.1) || (body.temperature ?? 0.1) < 0 || (body.temperature ?? 0.1) > 2
    || (maxTokens !== undefined && (!Number.isSafeInteger(maxTokens) || maxTokens < 1 || maxTokens > 32768))
    || body.stream !== undefined && typeof body.stream !== 'boolean'
    || body.prompt_cache_key !== undefined && body.prompt_cache_key !== 'gold-analysis'
    || !validReasoningParam(body.reasoning)
    || body.reasoning_effort !== undefined && !['none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max'].includes(body.reasoning_effort)
    || body.thinking !== undefined && (!isObject(body.thinking) || Object.keys(body.thinking).length !== 1
      || !['enabled', 'disabled'].includes(body.thinking.type))) return null;
  const normalizedInput = normalizeCompletionInput(body);
  if (!normalizedInput) return null;
  const text = completionTextFormat(body);
  if (text === null) return null;
  const resolvedTools = completionTools({ ...body, tool_choice: body.tool_choice ?? body.toolChoice });
  if (!resolvedTools || !resolvedTools.tools.length && (body.tool_choice ?? body.toolChoice) !== undefined) return null;
  return { tools: resolvedTools.tools, toolChoice: resolvedTools.toolChoice, text, normalizedInput };
}

export function createPiServer({
  baseUrl,
  apiKey,
  modelIds = [STRATEGIC_MODEL, FAST_MODEL],
  chatCompletionsModels = [],
  callbackBaseUrl = 'http://backend:8000',
  sharedSecret,
  callbackFetch = globalThis.fetch,
  enablePromptCaching = false,
  maxRetries = 2,
  maxTurns = 10,
  idleTimeoutMs,
  completionTimeoutMs,
  strategicTimeoutMs = null,
  maxInFlight,
  maxStrategicInFlight = 8,
  maxCompletionInFlight,
  fetch,
  host = '0.0.0.0',
  logger = createDefaultLogger(),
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

  const resolvedIdleTimeoutMs = idleTimeoutMs ?? completionTimeoutMs ?? DEFAULT_IDLE_TIMEOUT_MS;
  const resolvedMaxCompletionInFlight = maxCompletionInFlight ?? maxInFlight ?? 32;
  const resolvedMaxStrategicInFlight = maxStrategicInFlight;

  if (![resolvedIdleTimeoutMs, maxRetries, maxTurns, resolvedMaxStrategicInFlight, resolvedMaxCompletionInFlight]
    .every(Number.isSafeInteger)
    || resolvedIdleTimeoutMs < 1 || resolvedIdleTimeoutMs > maxTimerMs
    || (strategicTimeoutMs !== null && (!Number.isSafeInteger(strategicTimeoutMs) || strategicTimeoutMs < 1 || strategicTimeoutMs > maxTimerMs))
    || maxRetries < 0 || maxRetries > 5 || maxTurns < 1 || maxTurns > 12
    || resolvedMaxStrategicInFlight < 1 || resolvedMaxStrategicInFlight > 64
    || resolvedMaxCompletionInFlight < 1 || resolvedMaxCompletionInFlight > 128) {
    throw new Error('Invalid timeout, turn, retry or concurrency configuration');
  }
  const resolvedChatCompletionsModels = new Set(
    Array.from(chatCompletionsModels ?? [], value => String(value).trim()).filter(Boolean),
  );
  resolvedChatCompletionsModels.delete(STRATEGIC_MODEL);

  const allowedModels = new Set([
    ...modelIds.map(value => value.trim()).filter(Boolean),
    ...resolvedChatCompletionsModels,
  ]);
  if (![STRATEGIC_MODEL, FAST_MODEL].every(model => allowedModels.has(model))) {
    throw new Error('Both strategic and specialist models must be configured');
  }

  const gateway = createGateway({
    baseUrl: target.href.replace(/\/$/, ''),
    apiKey,
    modelIds: [...allowedModels],
    chatCompletionsModels: [...resolvedChatCompletionsModels],
    fetch,
    maxRetries,
    enablePromptCaching,
  });

  // 独立并发池：战略长连接与专员 /v1/complete 短/流式调用互不阻塞，彻底消除高品种数死锁
  let strategicInFlight = 0;
  let completionInFlight = 0;
  const inFlightSnapshot = () => ({ strategic: strategicInFlight, completion: completionInFlight });

  const logRequest = ({
    endpoint,
    model = null,
    stream = false,
    status,
    stopReason = null,
    durationMs,
    firstContentMs = null,
    reasoningChars = 0,
    contentChars = 0,
    error = null,
  }) => {
    const level = status >= 500 ? 'error' : status >= 400 ? 'warn' : 'info';
    logger(level, 'request_completed', {
      endpoint,
      model,
      stream,
      status,
      stopReason,
      durationMs,
      firstContentMs,
      reasoningChars,
      contentChars,
      inFlight: inFlightSnapshot(),
      ...(error ? { error } : {}),
    });
  };

  const server = createServer({ headersTimeout: 10000, requestTimeout: 30000 }, async (request, response) => {
    if (request.method === 'GET' && request.url === '/healthz') return send(response, 200, { status: 'ok' });
    if (request.method !== 'POST' || !['/v1/complete', '/v1/agent/strategic'].includes(request.url)) {
      request.resume();
      return send(response, 404, { error: 'not_found' });
    }

    const endpoint = request.url;
    const isComplete = endpoint === '/v1/complete';
    const startedAt = Date.now();

    if (isComplete) {
      if (completionInFlight >= resolvedMaxCompletionInFlight) {
        request.resume();
        send(response, 503, { error: 'busy', pool: 'completion' });
        logRequest({ endpoint, status: 503, durationMs: Date.now() - startedAt, error: 'busy:completion' });
        return;
      }
      completionInFlight += 1;
    } else {
      if (strategicInFlight >= resolvedMaxStrategicInFlight) {
        request.resume();
        send(response, 503, { error: 'busy', pool: 'strategic' });
        logRequest({ endpoint, model: STRATEGIC_MODEL, status: 503, durationMs: Date.now() - startedAt, error: 'busy:strategic' });
        return;
      }
      strategicInFlight += 1;
    }

    request.socket?.setTimeout?.(0);
    const disconnect = new AbortController();
    response.once('close', () => { if (!response.writableFinished) disconnect.abort(); });

    let sseStarted = false;
    let wantsStream = false;
    let reqModel = isComplete ? null : STRATEGIC_MODEL;
    let strategicDeadline;

    try {
      const body = await readBody(request);
      if (body === null) {
        send(response, 413, { error: 'body_too_large' });
        logRequest({ endpoint, model: reqModel, status: 413, durationMs: Date.now() - startedAt, error: 'body_too_large' });
        return;
      }
      if (body === undefined) {
        send(response, 400, { error: 'invalid_json' });
        logRequest({ endpoint, model: reqModel, status: 400, durationMs: Date.now() - startedAt, error: 'invalid_json' });
        return;
      }
      if (disconnect.signal.aborted) return;

      if (isComplete) {
        reqModel = typeof body.model === 'string' ? body.model : null;
        wantsStream = body.stream === true
          || String(request.headers.accept || '').toLowerCase().includes('text/event-stream');
        const parsed = completionRequest(body, allowedModels);
        if (!parsed) {
          send(response, 400, { error: 'invalid_completion_request' });
          logRequest({
            endpoint, model: reqModel, stream: wantsStream, status: 400,
            durationMs: Date.now() - startedAt, error: 'invalid_completion_request',
          });
          return;
        }

        if (wantsStream) {
          startSse(response);
          sseStarted = true;
        }

        const result = await complete(gateway, body, parsed, {
          signal: disconnect.signal,
          idleTimeoutMs: resolvedIdleTimeoutMs,
          onEvent: wantsStream
            ? (eventName, payload) => sendSseEvent(response, eventName, payload)
            : undefined,
        });

        if (disconnect.signal.aborted) {
          logRequest({
            endpoint, model: reqModel, stream: wantsStream, status: 499,
            stopReason: 'aborted',
            durationMs: result.timing?.durationMs ?? (Date.now() - startedAt),
            firstContentMs: result.timing?.firstContentMs ?? null,
            error: 'client_disconnected',
          });
          return;
        }

        if (result.timedOut || result.stopReason === 'aborted') {
          if (wantsStream) {
            sendSseEvent(response, 'error', { status: 504, error: 'deadline_exceeded', stopReason: 'aborted' });
            endSse(response);
          } else {
            send(response, 504, { error: 'deadline_exceeded' });
          }
          logRequest({
            endpoint, model: reqModel, stream: wantsStream, status: 504,
            stopReason: 'aborted',
            durationMs: result.timing?.durationMs ?? (Date.now() - startedAt),
            firstContentMs: result.timing?.firstContentMs ?? null,
            error: 'deadline_exceeded',
          });
          return;
        }

        if (result.stopReason === 'stop' || result.stopReason === 'toolUse') {
          if (wantsStream) {
            sendSseEvent(response, 'done', result);
            endSse(response);
          } else {
            send(response, 200, result);
          }
          logRequest({
            endpoint, model: reqModel, stream: wantsStream, status: 200,
            stopReason: result.stopReason,
            durationMs: result.timing?.durationMs ?? (Date.now() - startedAt),
            firstContentMs: result.timing?.firstContentMs ?? null,
            reasoningChars: result.reasoning?.length ?? 0,
            contentChars: result.content?.length ?? 0,
          });
          return;
        }

        if (wantsStream) {
          sendSseEvent(response, 'error', {
            status: 502,
            error: 'upstream_completion_failed',
            stopReason: result.stopReason,
          });
          endSse(response);
        } else {
          send(response, 502, { error: 'upstream_completion_failed', stopReason: result.stopReason });
        }
        logRequest({
          endpoint, model: reqModel, stream: wantsStream, status: 502,
          stopReason: result.stopReason,
          durationMs: result.timing?.durationMs ?? (Date.now() - startedAt),
          firstContentMs: result.timing?.firstContentMs ?? null,
          error: result.errorMessage || 'upstream_completion_failed',
        });
        return;
      }

      if (!validStrategicRequest(body)) {
        send(response, 400, { error: 'invalid_strategic_request' });
        logRequest({ endpoint, model: reqModel, status: 400, durationMs: Date.now() - startedAt, error: 'invalid_strategic_request' });
        return;
      }
      if (body.model !== undefined || body.tools !== undefined || body.messages !== undefined
        || body.callbackBaseUrl !== undefined || body.systemPrompt !== undefined) {
        send(response, 400, { error: 'invalid_strategic_request' });
        logRequest({ endpoint, model: reqModel, status: 400, durationMs: Date.now() - startedAt, error: 'invalid_strategic_request' });
        return;
      }

      let strategicSignal = disconnect.signal;
      if (strategicTimeoutMs !== null) {
        strategicDeadline = AbortSignal.timeout(strategicTimeoutMs);
        strategicSignal = AbortSignal.any([disconnect.signal, strategicDeadline]);
      }

      const result = await strategic(gateway, body, {
        callbackBaseUrl: callback.href,
        sharedSecret,
        callbackFetch,
        maxTurns,
        idleTimeoutMs: resolvedIdleTimeoutMs,
      }, strategicSignal);

      if (disconnect.signal.aborted) {
        logRequest({
          endpoint, model: reqModel, status: 499, stopReason: 'aborted',
          durationMs: result.timing?.durationMs ?? (Date.now() - startedAt),
          firstContentMs: result.timing?.firstContentMs ?? null,
          error: 'client_disconnected',
        });
        return;
      }

      if (strategicDeadline?.aborted || result.timedOut || result.stopReason === 'aborted') {
        send(response, 504, { error: 'deadline_exceeded' });
        logRequest({
          endpoint, model: reqModel, status: 504, stopReason: 'aborted',
          durationMs: result.timing?.durationMs ?? (Date.now() - startedAt),
          firstContentMs: result.timing?.firstContentMs ?? null,
          error: 'deadline_exceeded',
        });
        return;
      }
      if (result.stopReason === 'error') {
        send(response, 502, { error: 'strategic_agent_failed' });
        logRequest({
          endpoint, model: reqModel, status: 502, stopReason: 'error',
          durationMs: result.timing?.durationMs ?? (Date.now() - startedAt),
          firstContentMs: result.timing?.firstContentMs ?? null,
          error: 'strategic_agent_failed',
        });
        return;
      }
      if (!result.plan) {
        send(response, 422, { error: 'strategy_not_submitted' });
        logRequest({
          endpoint, model: reqModel, status: 422, stopReason: result.stopReason ?? null,
          durationMs: result.timing?.durationMs ?? (Date.now() - startedAt),
          firstContentMs: result.timing?.firstContentMs ?? null,
          error: 'strategy_not_submitted',
        });
        return;
      }

      const responsePayload = body.include_trace === true
        ? {
            plan: result.plan,
            terminate: true,
            trace: result.trace ?? { turns: result.turns ?? 0, reasoning: '', toolCalls: [] },
            usage: result.usage ?? {},
            timing: result.timing ?? {},
          }
        : { plan: result.plan, terminate: true };
      send(response, 200, responsePayload);
      logRequest({
        endpoint, model: reqModel, status: 200, stopReason: result.stopReason ?? 'toolUse',
        durationMs: result.timing?.durationMs ?? (Date.now() - startedAt),
        firstContentMs: result.timing?.firstContentMs ?? null,
      });
    } catch (err) {
      const isTimeout = Boolean(strategicDeadline?.aborted);
      const status = isTimeout ? 504 : 502;
      const errCode = isTimeout ? 'deadline_exceeded' : 'upstream_completion_failed';
      if (!disconnect.signal.aborted) {
        if (sseStarted) {
          sendSseEvent(response, 'error', { status, error: errCode, stopReason: isTimeout ? 'aborted' : 'error' });
          endSse(response);
        } else {
          send(response, status, { error: errCode });
        }
      }
      logRequest({
        endpoint, model: reqModel, stream: wantsStream,
        status: disconnect.signal.aborted ? 499 : status,
        stopReason: isTimeout ? 'aborted' : 'error',
        durationMs: Date.now() - startedAt,
        error: disconnect.signal.aborted ? 'client_disconnected' : (err?.message || errCode),
      });
    } finally {
      if (isComplete) completionInFlight -= 1;
      else strategicInFlight -= 1;
    }
  });

  // 禁止 Node HTTP server 底层 socket 超时掐断长活跃 SSE 流
  server.setTimeout(0);

  server.listenInternal = port => server.listen(port, host, () => {
    const bound = server.address();
    logger('info', 'pi_runtime_started', {
      host,
      port: typeof bound === 'object' && bound ? bound.port : port,
      models: [...allowedModels],
      chatCompletionsModels: [...resolvedChatCompletionsModels],
      maxStrategicInFlight: resolvedMaxStrategicInFlight,
      maxCompletionInFlight: resolvedMaxCompletionInFlight,
      idleTimeoutMs: resolvedIdleTimeoutMs,
      strategicTimeoutMs,
      maxRetries,
      enablePromptCaching,
    });
  });
  return server;
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const env = process.env;
  const chatCompletionsModels = parseCsvList(env.PI_CHAT_COMPLETIONS_MODELS);
  const server = createPiServer({
    baseUrl: env.LLM_BASE_URL || 'https://api.openai.com/v1',
    apiKey: env.LLM_API_KEY,
    modelIds: [
      STRATEGIC_MODEL,
      FAST_MODEL,
      env.PI_STRATEGIC_MODEL,
      env.PI_FAST_MODEL,
      env.LLM_MODEL,
      env.LLM_TRADE_MODEL,
      env.LLM_SPECIALIST_MODEL,
      env.LLM_FALLBACK_MODEL,
      ...chatCompletionsModels,
    ].filter(Boolean),
    chatCompletionsModels,
    callbackBaseUrl: env.PI_CALLBACK_BASE_URL || 'http://backend:8000',
    sharedSecret: env.PI_RUNTIME_SHARED_SECRET,
    enablePromptCaching: env.LLM_ENABLE_PROMPT_CACHING === 'true',
    maxRetries: env.LLM_MAX_RETRIES !== undefined && env.LLM_MAX_RETRIES !== '' ? Number(env.LLM_MAX_RETRIES) : 2,
    maxTurns: parseOptionalInt(env.PI_STRATEGIC_MAX_TURNS) ?? 8,
    idleTimeoutMs: parseOptionalInt(env.PI_IDLE_TIMEOUT_MS)
      ?? parseOptionalInt(env.PI_COMPLETION_TIMEOUT_MS)
      ?? DEFAULT_IDLE_TIMEOUT_MS,
    strategicTimeoutMs: parseOptionalInt(env.PI_STRATEGIC_TIMEOUT_MS) ?? null,
    maxStrategicInFlight: parseOptionalInt(env.PI_RUNTIME_MAX_STRATEGIC_INFLIGHT) ?? 8,
    maxCompletionInFlight: parseOptionalInt(env.PI_RUNTIME_MAX_COMPLETION_INFLIGHT)
      ?? parseOptionalInt(env.PI_RUNTIME_MAX_INFLIGHT)
      ?? 32,
    host: env.PI_RUNTIME_HOST || '0.0.0.0',
  });
  server.listenInternal(Number(env.PI_RUNTIME_PORT || 3000));
}
