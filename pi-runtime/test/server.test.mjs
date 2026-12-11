import assert from 'node:assert/strict';
import { randomBytes } from 'node:crypto';
import { once } from 'node:events';
import { test } from 'node:test';
import { setTimeout as delay } from 'node:timers/promises';
import { createPiServer } from '../src/server.mjs';
import { createThinkTagSplitter, splitReasoningAndContent, splitVisibleText } from '../src/thinking.mjs';

const strategic = 'qwen4-max';
const deepseek = 'deepseek-v4.1-flash';
const schema = { type: 'object', properties: { confidence: { type: 'integer' } }, required: ['confidence'] };
const completion = {
  model: strategic,
  messages: [{ role: 'system', content: 'Rules' }, { role: 'user', content: 'Analyze' }],
  tools: [{ name: 'submit_analysis', description: 'Submit', input_schema: schema }],
  tool_choice: { type: 'tool', name: 'submit_analysis' },
  prompt_cache_key: 'gold-analysis',
};

const strategy = {
  account_id: 'demo-1', symbol: 'XAUUSD', timeframe: 'H1', bar_time: 1796205600,
  run_id: 'test-strategy-run', prompt: 'Review the latest closed candles.',
};

function chunk(delta, finish_reason = null) {
  return { choices: [{ index: 0, delta, finish_reason }] };
}

function tool(index, id, args, name = 'submit_analysis') {
  return { index, id, type: 'function', function: { name, arguments: args } };
}

function sse(...chunks) {
  const frames = chunks.map(frame => `data: ${JSON.stringify({ id: 'fixture', ...frame })}\n\n`).join('');
  return new Response(frames + 'data: [DONE]\n\n', { headers: { 'content-type': 'text/event-stream' } });
}

function delayedSse(steps, signal) {
  const encoder = new TextEncoder();
  const stream = new ReadableStream({
    async start(controller) {
      const onAbort = () => {
        try { controller.error(signal.reason ?? new Error('aborted')); } catch {}
      };
      if (signal?.aborted) {
        onAbort();
        return;
      }
      signal?.addEventListener('abort', onAbort, { once: true });
      try {
        for (const step of steps) {
          if (step.waitMs) await delay(step.waitMs, undefined, { signal });
          if (signal?.aborted) return;
          if (step.frame !== undefined) {
            const line = `data: ${JSON.stringify({ id: 'fixture', ...step.frame })}\n\n`;
            controller.enqueue(encoder.encode(line));
          } else if (step.raw !== undefined) {
            controller.enqueue(encoder.encode(step.raw));
          }
        }
        if (!signal?.aborted) {
          controller.enqueue(encoder.encode('data: [DONE]\n\n'));
          controller.close();
        }
      } catch {
        // aborted by idle watchdog or client disconnect
      } finally {
        signal?.removeEventListener('abort', onAbort);
      }
    },
  });
  return new Response(stream, { headers: { 'content-type': 'text/event-stream' } });
}

function parseSseText(text) {
  const events = [];
  for (const block of text.split('\n\n')) {
    const trimmed = block.trim();
    if (!trimmed) continue;
    let event = 'message';
    const dataLines = [];
    for (const line of trimmed.split('\n')) {
      if (line.startsWith('event:')) event = line.slice(6).trim();
      else if (line.startsWith('data:')) dataLines.push(line.slice(5).trim());
    }
    events.push({ event, data: JSON.parse(dataLines.join('\n')) });
  }
  return events;
}

const testSecret = randomBytes(32).toString('hex');
const silentLogger = () => {};
const settings = {
  baseUrl: 'https://gateway.invalid/v1', apiKey: 'offline-secret-key-12345', modelIds: [strategic, deepseek],
  callbackBaseUrl: 'http://backend.invalid:8000',
  idleTimeoutMs: 3000, maxRetries: 0, logger: silentLogger,
};

async function start(t, options = {}) {
  const server = createPiServer({ ...settings, sharedSecret: testSecret, ...options });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  t.after(() => {
    server.closeAllConnections();
    return new Promise(resolve => server.close(resolve));
  });
  return (path, body, extraHeaders = {}) => fetch(`http://127.0.0.1:${server.address().port}${path}`, {
    method: 'POST',
    body: JSON.stringify(body),
    headers: { 'content-type': 'application/json', ...extraHeaders },
    signal: AbortSignal.timeout(10000),
  });
}

test('thinking splitter handles native fields, chunk-split <think> tags, and unclosed tags', () => {
  const split = splitReasoningAndContent('<think>step 1</think>visible<THINK>step 2</THINK> text');
  assert.deepEqual(split, { reasoning: 'step 1step 2', content: 'visible text' });
  assert.equal(splitVisibleText('<think>hidden</think>plain'), 'plain');

  const unclosed = splitReasoningAndContent('prefix<think>still thinking');
  assert.deepEqual(unclosed, { reasoning: 'still thinking', content: 'prefix' });

  const reasoning = [];
  const content = [];
  const splitter = createThinkTagSplitter({
    onReasoning: delta => reasoning.push(delta),
    onContent: delta => content.push(delta),
  });
  for (const part of ['hi ', '<th', 'ink>deep ', 'thought</thi', 'nk> answer', ' < 5']) {
    splitter.push(part);
  }
  splitter.flush();
  assert.equal(reasoning.join(''), 'deep thought');
  assert.equal(content.join(''), 'hi  answer < 5');
});

test('complete preserves schema, chooses lowest valid stream index, and reports usage & timing', async t => {
  let upstream;
  const request = await start(t, { fetch: async (resource, init) => {
    assert.equal(String(resource), 'https://gateway.invalid/v1/chat/completions');
    assert.equal(new Headers(init.headers).get('authorization'), 'Bearer offline-secret-key-12345');
    upstream = JSON.parse(init.body);
    return sse(
      chunk({ content: 'answer', tool_calls: [tool(3, 'third', '{"confidence":40}')] }),
      chunk({ tool_calls: [tool(0, 'malformed', '{"confidence":'), tool(1, 'first', '{"confidence":')] }),
      chunk({ tool_calls: [{ index: 1, function: { arguments: '80}' } }] }, 'tool_calls'),
      { choices: [], usage: { prompt_tokens: 100, completion_tokens: 14, prompt_tokens_details: { cached_tokens: 25 } } },
    );
  } });
  const response = await request('/v1/complete', completion);
  assert.equal(response.status, 200);
  const result = await response.json();
  assert.equal(result.content, 'answer');
  assert.equal(result.reasoning, '');
  assert.deepEqual(result.toolUse, { id: 'first', name: 'submit_analysis', input: { confidence: 80 } });
  assert.equal(result.usage.inputTokens, 100);
  assert.equal(result.usage.cacheReadTokens, 25);
  assert.equal(result.rawUsage.completion_tokens, 14);
  assert.equal(typeof result.timing.durationMs, 'number');
  assert.equal(typeof result.timing.firstContentMs, 'number');
  assert.deepEqual(upstream.messages, completion.messages);
  assert.deepEqual(upstream.tools[0].function.parameters, schema);
  assert.deepEqual(upstream.tool_choice, { type: 'function', function: { name: 'submit_analysis' } });
  assert.equal(upstream.thinking, undefined);
  assert.equal(upstream.reasoning_effort, undefined);
  assert.equal(upstream.max_tokens, 32768);
  assert.equal(upstream.prompt_cache_key, 'gold-analysis');
});

test('complete handles all configured models uniformly without deepseek special overrides', async t => {
  const seen = [];
  const request = await start(t, { fetch: async (_resource, init) => {
    seen.push(JSON.parse(init.body));
    return sse(chunk({ content: 'done' }, 'stop'));
  } });

  // No explicit thinking/reasoning_effort → neither model gets injected defaults or contradictory flags
  for (const model of [strategic, deepseek]) {
    const res = await request('/v1/complete', {
      model,
      messages: [{ role: 'user', content: 'hi' }],
    });
    assert.equal(res.status, 200);
    assert.equal(seen.at(-1).thinking, undefined);
    assert.equal(seen.at(-1).reasoning_effort, undefined);
    assert.equal(seen.at(-1).max_tokens, 32768);
  }

  // Explicit thinking / reasoning_effort / tool_choice / prompt_cache_key passed through uniformly
  for (const [input, expected] of [['auto', 'auto'], ['none', 'none'], ['any', 'required']]) {
    const response = await request('/v1/complete', {
      ...completion,
      model: deepseek,
      tool_choice: { type: input },
      thinking: { type: 'enabled' },
      reasoning_effort: 'medium',
    });
    assert.equal(response.status, 200);
    assert.equal(seen.at(-1).tool_choice, expected);
    assert.deepEqual(seen.at(-1).thinking, { type: 'enabled' });
    assert.equal(seen.at(-1).reasoning_effort, 'medium');
    assert.equal(seen.at(-1).prompt_cache_key, 'gold-analysis');
  }

  for (const invalid of [{ ...completion, baseUrl: 'https://other.invalid' }, { ...completion, model: 'unknown' }]) {
    assert.equal((await request('/v1/complete', invalid)).status, 400);
  }
  assert.equal(seen.length, 5);
});

test('complete streams SSE events and separates native reasoning, <think> tags, and visible content', async t => {
  const request = await start(t, { fetch: async () => sse(
    chunk({ reasoning_content: 'native-1 ' }),
    chunk({ reasoning_details: [{ text: 'native-2 ' }] }),
    chunk({ content: '<th' }),
    chunk({ content: 'ink>tag-reason</thi' }),
    chunk({ content: 'nk>visible ' }),
    chunk({ content: 'body', tool_calls: [tool(0, 't1', '{"confidence":77}')] }, 'tool_calls'),
  ) });

  const response = await request('/v1/complete', { ...completion, stream: true });
  assert.equal(response.status, 200);
  assert.match(response.headers.get('content-type') || '', /text\/event-stream/);
  const events = parseSseText(await response.text());

  const reasoningDeltas = events.filter(e => e.event === 'reasoning').map(e => e.data.delta).join('');
  const contentDeltas = events.filter(e => e.event === 'content').map(e => e.data.delta).join('');
  const toolEvents = events.filter(e => e.event === 'tool_call');
  const doneEvent = events.find(e => e.event === 'done');

  assert.equal(reasoningDeltas, 'native-1 native-2 tag-reason');
  assert.equal(contentDeltas, 'visible body');
  assert.ok(toolEvents.length >= 1);
  assert.ok(doneEvent);
  assert.equal(doneEvent.data.reasoning, 'native-1 native-2 tag-reason');
  assert.equal(doneEvent.data.content, 'visible body');
  assert.deepEqual(doneEvent.data.toolUse, { id: 't1', name: 'submit_analysis', input: { confidence: 77 } });
  assert.equal(doneEvent.data.stopReason, 'toolUse');
  assert.equal(typeof doneEvent.data.timing.firstContentMs, 'number');
  assert.equal(typeof doneEvent.data.timing.durationMs, 'number');
});

test('complete succeeds when total stream duration exceeds idleTimeoutMs as long as real content keeps arriving', async t => {
  const request = await start(t, {
    idleTimeoutMs: 120,
    fetch: async (_url, init) => delayedSse([
      { waitMs: 50, frame: chunk({ reasoning_content: 'r1 ' }) },
      { waitMs: 50, frame: chunk({ reasoning_content: 'r2 ' }) },
      { waitMs: 50, frame: chunk({ content: 'part1 ' }) },
      { waitMs: 50, frame: chunk({ content: 'part2' }) },
      { waitMs: 50, frame: chunk({ content: '!' }, 'stop') },
    ], init.signal),
  });

  // Total duration ~250ms > idleTimeoutMs (120ms), but each gap is 50ms < 120ms → MUST succeed!
  const response = await request('/v1/complete', {
    model: deepseek,
    messages: [{ role: 'user', content: 'long output' }],
    stream: true,
  });
  assert.equal(response.status, 200);
  const events = parseSseText(await response.text());
  const done = events.find(e => e.event === 'done');
  assert.ok(done, 'active long stream must complete without idle timeout');
  assert.equal(done.data.reasoning, 'r1 r2 ');
  assert.equal(done.data.content, 'part1 part2!');
  assert.ok(done.data.timing.durationMs >= 200);
});

test('complete aborts with 504 when silence exceeds idleTimeoutMs and empty deltas do not reset timer', async t => {
  // Case 1: consecutive silence after initial content (SSE mode)
  const silentReq = await start(t, {
    idleTimeoutMs: 90,
    fetch: async (_url, init) => delayedSse([
      { waitMs: 10, frame: chunk({ content: 'started' }) },
      { waitMs: 300, frame: chunk({ content: 'too late' }, 'stop') },
    ], init.signal),
  });
  const sseRes = await silentReq('/v1/complete', {
    model: deepseek,
    messages: [{ role: 'user', content: 'stall' }],
    stream: true,
  });
  assert.equal(sseRes.status, 200);
  const sseEvents = parseSseText(await sseRes.text());
  assert.ok(!sseEvents.some(e => e.event === 'done'));
  const errEvt = sseEvents.find(e => e.event === 'error');
  assert.ok(errEvt);
  assert.equal(errEvt.data.status, 504);
  assert.equal(errEvt.data.error, 'deadline_exceeded');

  // Case 2: empty delta: {} and usage-only frames every 25ms must NOT reset 90ms idle timer (JSON mode)
  const keepaliveReq = await start(t, {
    idleTimeoutMs: 90,
    fetch: async (_url, init) => delayedSse([
      { waitMs: 25, frame: chunk({}) },
      { waitMs: 25, frame: chunk({ role: 'assistant', content: '' }) },
      { waitMs: 25, frame: { choices: [], usage: { prompt_tokens: 10 } } },
      { waitMs: 25, frame: chunk({ tool_calls: [] }) },
      { waitMs: 25, frame: chunk({}) },
      { waitMs: 25, frame: chunk({ content: 'never reached' }, 'stop') },
    ], init.signal),
  });
  const jsonRes = await keepaliveReq('/v1/complete', {
    model: deepseek,
    messages: [{ role: 'user', content: 'empty frames' }],
  });
  assert.equal(jsonRes.status, 504);
  assert.deepEqual(await jsonRes.json(), { error: 'deadline_exceeded' });
});

test('complete discards text and tool data when upstream stream terminates early (JSON and SSE)', async t => {
  const request = await start(t, { fetch: async () => sse(chunk({
    content: 'partial content', tool_calls: [tool(0, 'partial', '{"confidence":90}')],
  })) });

  const jsonRes = await request('/v1/complete', completion);
  assert.equal(jsonRes.status, 502);
  assert.deepEqual(await jsonRes.json(), { error: 'upstream_completion_failed', stopReason: 'error' });

  const sseRes = await request('/v1/complete', { ...completion, stream: true });
  assert.equal(sseRes.status, 200);
  const events = parseSseText(await sseRes.text());
  assert.ok(!events.some(e => e.event === 'done'));
  const errEvt = events.find(e => e.event === 'error');
  assert.equal(errEvt?.data.status, 502);
  assert.equal(errEvt?.data.error, 'upstream_completion_failed');
});

test('strategic and completion concurrency pools are isolated and never block each other', async t => {
  let releaseStrategic;
  const strategicGate = new Promise(resolve => { releaseStrategic = resolve; });
  let strategicEntered;
  const strategicRunning = new Promise(resolve => { strategicEntered = resolve; });

  const request = await start(t, {
    maxStrategicInFlight: 1,
    maxCompletionInFlight: 2,
    fetch: async (_url, init) => {
      const body = JSON.parse(init.body);
      if (body.model === strategic) {
        strategicEntered();
        await strategicGate;
        return sse(chunk({ tool_calls: [tool(0, 'sub', JSON.stringify({
          bias: 'hold', confidence: 70, summary: 'hold',
        }), 'submit_strategy_plan')] }, 'tool_calls'));
      }
      return sse(chunk({ content: 'fast ok' }, 'stop'));
    },
    callbackFetch: async () => Response.json({ passed: true, terminate: true, plan: { bias: 'hold' } }),
  });

  // Occupy 100% of strategic pool (1/1)
  const firstStrategic = request('/v1/agent/strategic', strategy);
  await strategicRunning;

  // 2nd strategic request must get 503 from strategic pool
  const secondStrategic = await request('/v1/agent/strategic', strategy);
  assert.equal(secondStrategic.status, 503);
  assert.deepEqual(await secondStrategic.json(), { error: 'busy', pool: 'strategic' });

  // Meanwhile /v1/complete MUST succeed because completion pool is isolated!
  const compRes = await request('/v1/complete', {
    model: deepseek,
    messages: [{ role: 'user', content: 'specialist while strategic full' }],
  });
  assert.equal(compRes.status, 200);
  assert.equal((await compRes.json()).content, 'fast ok');

  releaseStrategic();
  const firstRes = await firstStrategic;
  assert.equal(firstRes.status, 200);
});

test('strategic corrects a rejected proposal and returns the Python-approved plan only', async t => {
  let turns = 0;
  const callbacks = [];
  const accepted = { plan_id: 'plan-demo', bias: 'hold', confidence: 72 };
  const request = await start(t, {
    fetch: async (_resource, init) => {
      const body = JSON.parse(init.body);
      assert.equal(body.model, strategic);
      assert.equal(body.max_tokens, 32768);
      assert.equal(body.reasoning_effort, 'max');
      assert.deepEqual(body.thinking, { type: 'enabled' });
      assert.ok(!body.tools.some(entry => entry.function.name.includes('order')));
      assert.ok(!body.tools.some(entry => entry.function.name === 'run_arbitration_specialist'));
      turns += 1;
      if (turns === 1) {
        return sse(chunk({ tool_calls: [tool(0, 'memory', '{}', 'get_strategy_memory')] }, 'tool_calls'));
      }
      if (turns === 3) {
        assert.ok(body.messages.some(message => message.role === 'tool' && /TP2 R:R/.test(message.content)));
      }
      assert.ok(turns < 4, 'validated submission should end the loop');
      return sse(chunk({ tool_calls: [tool(0, `submit${turns}`, JSON.stringify({
        active_plan_status: 'invalidate',
        bias: 'hold', confidence: 72, summary: 'Wait for confirmation',
      }), 'submit_strategy_plan')] }, 'tool_calls'));
    },
    callbackFetch: async (url, init) => {
      assert.ok(init.headers['x-pi-runtime-secret'] === testSecret, 'callback must carry the test secret');
      const { input, ...scope } = JSON.parse(init.body);
      const { prompt: _prompt, ...expected } = strategy;
      assert.deepEqual(scope, expected);
      const path = new URL(url).pathname;
      callbacks.push(path);
      if (path === '/_internal/pi/memory') return Response.json({ summary: 'Hold after invalidation' });
      assert.equal(path, '/_internal/pi/submit-strategy-plan');
      assert.equal(input.confidence, 72);
      return turns === 2
        ? Response.json({ passed: false, error: 'TP2 R:R below threshold' }, { status: 422 })
        : Response.json({ passed: true, plan: accepted, terminate: true });
    },
  });
  const response = await request('/v1/agent/strategic', strategy);
  assert.equal(response.status, 200);
  assert.deepEqual(await response.json(), { plan: accepted, terminate: true });
  assert.equal(turns, 3);
  assert.deepEqual(callbacks, ['/_internal/pi/memory', '/_internal/pi/submit-strategy-plan',
    '/_internal/pi/submit-strategy-plan']);
});

test('strategic honors per-turn idle watchdog and bounds unsubmitted turns', async t => {
  let turns = 0;
  const request = await start(t, { maxTurns: 2, fetch: async () => {
    turns += 1;
    return sse(chunk({ content: 'I have not submitted a plan' }, 'stop'));
  } });
  const unsubmitted = await request('/v1/agent/strategic', strategy);
  assert.equal(unsubmitted.status, 422);
  assert.equal((await unsubmitted.json()).error, 'strategy_not_submitted');
  assert.equal(turns, 2);

  // Active slow streaming turn (total duration > idleTimeoutMs, frame gap < idleTimeoutMs) succeeds
  const slowActive = await start(t, {
    idleTimeoutMs: 120,
    fetch: (_url, init) => delayedSse([
      { waitMs: 45, frame: chunk({ reasoning_content: 'thinking 1 ' }) },
      { waitMs: 45, frame: chunk({ reasoning_content: 'thinking 2 ' }) },
      { waitMs: 45, frame: chunk({ tool_calls: [tool(0, 'sub1', '{"bias":"hold",', 'submit_strategy_plan')] }) },
      { waitMs: 45, frame: chunk({ tool_calls: [{ index: 0, function: { arguments: '"confidence":75,"summary":"ok"}' } }] }, 'tool_calls') },
    ], init.signal),
    callbackFetch: async () => Response.json({ passed: true, terminate: true, plan: { bias: 'hold', confidence: 75 } }),
  });
  const slowRes = await slowActive('/v1/agent/strategic', strategy);
  assert.equal(slowRes.status, 200);
  assert.equal((await slowRes.json()).terminate, true);

  // Per-turn idle timeout triggers 504 even without strategicTimeoutMs
  const idleDeadline = await start(t, {
    idleTimeoutMs: 70,
    fetch: (_url, init) => new Promise((_resolve, reject) => {
      init.signal.addEventListener('abort', () => reject(init.signal.reason), { once: true });
    }),
  });
  assert.equal((await idleDeadline('/v1/agent/strategic', strategy)).status, 504);

  // Explicit strategicTimeoutMs still works when configured
  const explicitDeadline = await start(t, {
    idleTimeoutMs: 3000,
    strategicTimeoutMs: 60,
    fetch: (_url, init) => new Promise((_resolve, reject) => {
      init.signal.addEventListener('abort', () => reject(init.signal.reason), { once: true });
    }),
  });
  assert.equal((await explicitDeadline('/v1/agent/strategic', strategy)).status, 504);
});

test('structured logging emits startup and request metadata without leaking secrets', async t => {
  const logs = [];
  const server = createPiServer({
    ...settings,
    sharedSecret: testSecret,
    host: '127.0.0.1',
    logger: (level, event, fields) => logs.push({ level, event, ...fields }),
    fetch: async () => sse(chunk({ reasoning_content: 'r', content: 'ok' }, 'stop')),
  });
  server.listenInternal(0);
  await once(server, 'listening');
  t.after(() => {
    server.closeAllConnections();
    return new Promise(resolve => server.close(resolve));
  });

  const res = await fetch(`http://127.0.0.1:${server.address().port}/v1/complete`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ model: deepseek, messages: [{ role: 'user', content: 'hi' }], stream: true }),
  });
  assert.equal(res.status, 200);
  await res.text();

  const started = logs.find(entry => entry.event === 'pi_runtime_started');
  assert.ok(started);
  assert.equal(started.maxStrategicInFlight, 8);
  assert.equal(started.maxCompletionInFlight, 32);
  assert.equal(started.idleTimeoutMs, 3000);

  const completed = logs.find(entry => entry.event === 'request_completed');
  assert.ok(completed);
  assert.equal(completed.endpoint, '/v1/complete');
  assert.equal(completed.model, deepseek);
  assert.equal(completed.stream, true);
  assert.equal(completed.status, 200);
  assert.equal(completed.stopReason, 'stop');
  assert.equal(completed.reasoningChars, 1);
  assert.equal(completed.contentChars, 2);
  assert.deepEqual(completed.inFlight, { strategic: 0, completion: 1 });

  const serialized = JSON.stringify(logs);
  assert.ok(!serialized.includes(settings.apiKey), 'must never log API key');
  assert.ok(!serialized.includes(testSecret), 'must never log shared secret');
});

test('strategic supports active_plan_status keep when AI judges active plan still valid', async t => {
  let submittedInput;
  const kept = { active_plan_status: 'keep', kept_plan_id: 'plan-1', bias: 'buy', confidence: 80 };
  const request = await start(t, {
    fetch: async (_resource, init) => {
      const body = JSON.parse(init.body);
      const submitTool = body.tools.find(entry => entry.function.name === 'submit_strategy_plan');
      assert.deepEqual(submitTool.function.parameters.properties.active_plan_status.enum, ['keep', 'invalidate', 'none']);
      return sse(chunk({ tool_calls: [tool(0, 'keep1', JSON.stringify({
        active_plan_status: 'keep',
        bias: 'buy',
        confidence: 80,
        summary: 'Active plan thesis still holds',
      }), 'submit_strategy_plan')] }, 'tool_calls'));
    },
    callbackFetch: async (url, init) => {
      const { input } = JSON.parse(init.body);
      if (new URL(url).pathname === '/_internal/pi/submit-strategy-plan') {
        submittedInput = input;
        return Response.json({ passed: true, plan: kept, terminate: true });
      }
      return Response.json({});
    },
  });

  const response = await request('/v1/agent/strategic', strategy);
  assert.equal(response.status, 200);
  assert.deepEqual(await response.json(), { plan: kept, terminate: true });
  assert.equal(submittedInput.active_plan_status, 'keep');
});
