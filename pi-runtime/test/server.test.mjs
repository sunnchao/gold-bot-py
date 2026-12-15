import assert from 'node:assert/strict';
import { randomBytes } from 'node:crypto';
import { once } from 'node:events';
import { test } from 'node:test';
import { setTimeout as delay } from 'node:timers/promises';
import { createPiServer } from '../src/server.mjs';
import { createThinkTagSplitter, splitReasoningAndContent, splitVisibleText } from '../src/thinking.mjs';

const strategic = 'qwen4-max';
const deepseek = 'deepseek-v4.1-flash';
const deepseek1214 = 'deepseek-v4.1-flash-1214';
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

// ── OpenAI Responses SSE fixture helpers ──────────────────────────────────────

function respCreated(id = 'resp_fixture') {
  return { type: 'response.created', response: { id, object: 'response', status: 'in_progress', output: [] } };
}
function respInProgress(id = 'resp_fixture') {
  return { type: 'response.in_progress', response: { id, object: 'response', status: 'in_progress', output: [] } };
}
function respReasoningAdded(output_index = 0, id = 'rs_0') {
  return { type: 'response.output_item.added', output_index, item: { id, type: 'reasoning', status: 'in_progress', summary: [] } };
}
function respReasoningDelta(delta, output_index = 0, item_id = 'rs_0') {
  return { type: 'response.reasoning_summary_text.delta', output_index, item_id, summary_index: 0, delta };
}
function respReasoningDone(text, output_index = 0, id = 'rs_0') {
  return {
    type: 'response.output_item.done',
    output_index,
    item: { id, type: 'reasoning', status: 'completed', summary: [{ type: 'summary_text', text }] },
  };
}
function respTextAdded(output_index = 0, id = 'msg_0') {
  return { type: 'response.output_item.added', output_index, item: { id, type: 'message', role: 'assistant', status: 'in_progress', content: [] } };
}
function respTextDelta(delta, output_index = 0, item_id = 'msg_0') {
  return { type: 'response.output_text.delta', output_index, item_id, content_index: 0, delta };
}
function respTextDone(text, output_index = 0, id = 'msg_0') {
  return {
    type: 'response.output_item.done',
    output_index,
    item: { id, type: 'message', role: 'assistant', status: 'completed', content: [{ type: 'output_text', text }] },
  };
}
function respToolAdded(output_index, call_id, name = 'submit_analysis', id = `fc_${call_id}`) {
  return {
    type: 'response.output_item.added',
    output_index,
    item: { id, type: 'function_call', call_id, name, arguments: '', status: 'in_progress' },
  };
}
function respToolArgsDelta(output_index, delta, item_id) {
  return { type: 'response.function_call_arguments.delta', output_index, item_id, delta };
}
function respToolDone(output_index, call_id, args, name = 'submit_analysis', id = `fc_${call_id}`) {
  return {
    type: 'response.output_item.done',
    output_index,
    item: { id, type: 'function_call', call_id, name, arguments: args, status: 'completed' },
  };
}
function respCompleted(usage = undefined, id = 'resp_fixture') {
  return {
    type: 'response.completed',
    response: { id, object: 'response', status: 'completed', output: [], ...(usage ? { usage } : {}) },
  };
}

function respSse(...events) {
  const frames = events.map(ev => `event: ${ev.type}\ndata: ${JSON.stringify(ev)}\n\n`).join('');
  return new Response(frames, { headers: { 'content-type': 'text/event-stream' } });
}

function simpleTextResp(text, usage = undefined) {
  return respSse(
    respCreated(),
    respTextAdded(0),
    respTextDelta(text, 0),
    respTextDone(text, 0),
    respCompleted(usage),
  );
}

function simpleToolResp(callId, name, argsObj, usage = undefined) {
  const args = typeof argsObj === 'string' ? argsObj : JSON.stringify(argsObj);
  return respSse(
    respCreated(),
    respToolAdded(0, callId, name),
    respToolArgsDelta(0, args, `fc_${callId}`),
    respToolDone(0, callId, args, name),
    respCompleted(usage),
  );
}

function delayedRespSse(steps, signal) {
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
          if (step.event !== undefined) {
            const line = `event: ${step.event.type}\ndata: ${JSON.stringify(step.event)}\n\n`;
            controller.enqueue(encoder.encode(line));
          }
        }
        if (!signal?.aborted) {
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

// ── OpenAI Chat Completions SSE fixture helpers ──────────────────────────────

function chatChunk(delta = {}, { finishReason = null, usage = undefined, id = 'chatcmpl_fixture', model = deepseek1214 } = {}) {
  const chunk = {
    id,
    object: 'chat.completion.chunk',
    created: 1797302489,
    model,
    choices: delta === null ? [] : [{ index: 0, delta, finish_reason: finishReason }],
  };
  if (usage !== undefined) chunk.usage = usage;
  return chunk;
}

function chatSse(chunks, { includeDone = true } = {}) {
  const frames = chunks.map(chunk => `data: ${JSON.stringify(chunk)}\n\n`).join('')
    + (includeDone ? 'data: [DONE]\n\n' : '');
  return new Response(frames, { headers: { 'content-type': 'text/event-stream' } });
}

function delayedChatSse(steps, signal, { includeDone = true } = {}) {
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
          if (step.chunk !== undefined) {
            controller.enqueue(encoder.encode(`data: ${JSON.stringify(step.chunk)}\n\n`));
          }
        }
        if (!signal?.aborted) {
          if (includeDone) controller.enqueue(encoder.encode('data: [DONE]\n\n'));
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

test('complete uses OpenAI Responses endpoint, flat tools/tool_choice, lowest output_index, and accurate usage', async t => {
  let upstream;
  const request = await start(t, { fetch: async (resource, init) => {
    assert.equal(String(resource), 'https://gateway.invalid/v1/responses');
    assert.equal(new Headers(init.headers).get('authorization'), 'Bearer offline-secret-key-12345');
    upstream = JSON.parse(init.body);
    return respSse(
      respCreated(),
      respTextAdded(0),
      respTextDelta('answer', 0),
      respTextDone('answer', 0),
      // output_index 3 arrives before output_index 1 & malformed output_index 0-like tool (output_index 1)
      respToolAdded(3, 'third', 'submit_analysis'),
      respToolArgsDelta(3, '{"confidence":40}', 'fc_third'),
      respToolDone(3, 'third', '{"confidence":40}', 'submit_analysis'),
      respToolAdded(1, 'malformed', 'submit_analysis'),
      respToolArgsDelta(1, '{"confidence":', 'fc_malformed'),
      respToolDone(1, 'malformed', '{"confidence":', 'submit_analysis'),
      respToolAdded(2, 'first', 'submit_analysis'),
      respToolArgsDelta(2, '{"confidence":', 'fc_first'),
      respToolArgsDelta(2, '80}', 'fc_first'),
      respToolDone(2, 'first', '{"confidence":80}', 'submit_analysis'),
      respCompleted({
        input_tokens: 100,
        output_tokens: 14,
        total_tokens: 114,
        input_tokens_details: { cached_tokens: 25 },
        output_tokens_details: { reasoning_tokens: 4 },
      }),
    );
  } });
  const response = await request('/v1/complete', completion);
  assert.equal(response.status, 200);
  const result = await response.json();
  assert.equal(result.content, 'answer');
  assert.equal(result.reasoning, '');
  assert.deepEqual(result.toolUse, { id: 'first', name: 'submit_analysis', input: { confidence: 80 } });
  // input_tokens=100 already includes cached_tokens=25 — must NOT double-count!
  assert.equal(result.usage.inputTokens, 100);
  assert.equal(result.usage.outputTokens, 14);
  assert.equal(result.usage.cacheReadTokens, 25);
  assert.equal(result.usage.reasoningTokens, 4);
  assert.equal(result.usage.totalTokens, 114);
  assert.equal(result.rawUsage.output_tokens, 14);
  assert.equal(typeof result.timing.durationMs, 'number');
  assert.equal(typeof result.timing.firstContentMs, 'number');

  // Verify OpenAI Responses wire format
  assert.equal(upstream.store, false);
  assert.equal(upstream.max_output_tokens, 32768);
  assert.equal(upstream.prompt_cache_key, 'gold-analysis');
  assert.deepEqual(upstream.input, [
    { role: 'system', content: 'Rules' },
    { role: 'user', content: [{ type: 'input_text', text: 'Analyze' }] },
  ]);
  assert.deepEqual(upstream.tools[0], {
    type: 'function',
    name: 'submit_analysis',
    description: 'Submit',
    parameters: schema,
  });
  assert.deepEqual(upstream.tool_choice, { type: 'function', name: 'submit_analysis' });
  assert.equal(upstream.reasoning, undefined);
});

test('complete supports native Responses structured input (instructions/input) and structured output (text.format json_schema)', async t => {
  const seen = [];
  const request = await start(t, { fetch: async (_resource, init) => {
    seen.push(JSON.parse(init.body));
    return simpleTextResp('{"bias":"bullish","confidence":88}');
  } });

  const jsonSchemaFormat = {
    format: {
      type: 'json_schema',
      name: 'technical_analysis',
      strict: true,
      schema: {
        type: 'object',
        additionalProperties: false,
        required: ['bias', 'confidence'],
        properties: { bias: { type: 'string' }, confidence: { type: 'integer' } },
      },
    },
  };

  // Native Responses instructions + structured input + text.format + max_output_tokens + reasoning
  const r1 = await request('/v1/complete', {
    model: deepseek,
    instructions: 'Return strict JSON.',
    input: [
      { role: 'user', content: [{ type: 'input_text', text: 'Layer 1 context' }] },
      { role: 'user', content: 'Layer 2 live' },
    ],
    text: jsonSchemaFormat,
    max_output_tokens: 4096,
    reasoning: { effort: 'none' },
  });
  assert.equal(r1.status, 200);
  assert.equal((await r1.json()).content, '{"bias":"bullish","confidence":88}');
  assert.deepEqual(seen[0].input, [
    { role: 'system', content: 'Return strict JSON.' },
    { role: 'user', content: [{ type: 'input_text', text: 'Layer 1 context' }] },
    { role: 'user', content: [{ type: 'input_text', text: 'Layer 2 live' }] },
  ]);
  assert.deepEqual(seen[0].text, jsonSchemaFormat);
  assert.equal(seen[0].max_output_tokens, 4096);
  assert.deepEqual(seen[0].reasoning, { effort: 'none' });

  // Alias response_format normalizes to Responses text.format
  const r2 = await request('/v1/complete', {
    model: strategic,
    messages: [{ role: 'user', content: 'json please' }],
    response_format: {
      type: 'json_schema',
      json_schema: {
        name: 'sr_analysis',
        strict: true,
        schema: { type: 'object', properties: { ok: { type: 'boolean' } }, required: ['ok'], additionalProperties: false },
      },
    },
  });
  assert.equal(r2.status, 200);
  assert.equal(seen[1].text.format.type, 'json_schema');
  assert.equal(seen[1].text.format.name, 'sr_analysis');

  // Reject conflicting input + messages, or invalid text.format
  assert.equal((await request('/v1/complete', {
    model: deepseek,
    input: 'hi',
    messages: [{ role: 'user', content: 'hi' }],
  })).status, 400);
  assert.equal((await request('/v1/complete', {
    model: deepseek,
    input: 'hi',
    text: { format: { type: 'json_schema', name: 'bad name!', schema: {} } },
  })).status, 400);
});

test('complete handles all configured models uniformly on Responses protocol', async t => {
  const seen = [];
  const request = await start(t, { fetch: async (_resource, init) => {
    seen.push(JSON.parse(init.body));
    return simpleTextResp('done');
  } });

  for (const model of [strategic, deepseek]) {
    const res = await request('/v1/complete', {
      model,
      messages: [{ role: 'user', content: 'hi' }],
    });
    assert.equal(res.status, 200);
    assert.equal(seen.at(-1).reasoning, undefined);
    assert.equal(seen.at(-1).max_output_tokens, 32768);
  }

  for (const [inputChoice, expected] of [['auto', 'auto'], ['none', 'none'], ['any', 'required']]) {
    const response = await request('/v1/complete', {
      ...completion,
      model: deepseek,
      tool_choice: { type: inputChoice },
      thinking: { type: 'enabled' },
      reasoning_effort: 'medium',
    });
    assert.equal(response.status, 200);
    assert.equal(seen.at(-1).tool_choice, expected);
    assert.deepEqual(seen.at(-1).reasoning, { effort: 'medium', summary: 'auto' });
    assert.equal(seen.at(-1).prompt_cache_key, 'gold-analysis');
  }

  // thinking: disabled maps cleanly to Responses reasoning: { effort: 'none' }
  const disabledRes = await request('/v1/complete', {
    model: deepseek,
    messages: [{ role: 'user', content: 'fast' }],
    thinking: { type: 'disabled' },
    reasoning_effort: 'max',
  });
  assert.equal(disabledRes.status, 200);
  assert.deepEqual(seen.at(-1).reasoning, { effort: 'none' });
  assert.equal(seen.at(-1).thinking, undefined);

  for (const invalid of [{ ...completion, baseUrl: 'https://other.invalid' }, { ...completion, model: 'unknown' }]) {
    assert.equal((await request('/v1/complete', invalid)).status, 400);
  }
  assert.equal(seen.length, 6);
});

test('complete streams SSE events and separates native Responses reasoning, <think> tags, and visible content', async t => {
  const request = await start(t, { fetch: async () => respSse(
    respCreated(),
    respReasoningAdded(0),
    respReasoningDelta('native-1 ', 0),
    respReasoningDelta('native-2 ', 0),
    respReasoningDone('native-1 native-2 ', 0),
    respTextAdded(1),
    respTextDelta('<th', 1),
    respTextDelta('ink>tag-reason</thi', 1),
    respTextDelta('nk>visible ', 1),
    respTextDelta('body', 1),
    respTextDone('<think>tag-reason</think>visible body', 1),
    respToolAdded(2, 't1', 'submit_analysis'),
    respToolArgsDelta(2, '{"confidence":77}', 'fc_t1'),
    respToolDone(2, 't1', '{"confidence":77}', 'submit_analysis'),
    respCompleted(),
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

test('complete succeeds when total stream duration exceeds idleTimeoutMs as long as real Responses deltas keep arriving', async t => {
  const request = await start(t, {
    idleTimeoutMs: 120,
    fetch: async (_url, init) => delayedRespSse([
      { waitMs: 10, event: respCreated() },
      { waitMs: 40, event: respReasoningAdded(0) },
      { waitMs: 50, event: respReasoningDelta('r1 ', 0) },
      { waitMs: 50, event: respReasoningDelta('r2 ', 0) },
      { waitMs: 10, event: respReasoningDone('r1 r2 ', 0) },
      { waitMs: 10, event: respTextAdded(1) },
      { waitMs: 50, event: respTextDelta('part1 ', 1) },
      { waitMs: 50, event: respTextDelta('part2!', 1) },
      { waitMs: 10, event: respTextDone('part1 part2!', 1) },
      { waitMs: 10, event: respCompleted() },
    ], init.signal),
  });

  const response = await request('/v1/complete', {
    model: deepseek,
    messages: [{ role: 'user', content: 'long output' }],
    stream: true,
  });
  assert.equal(response.status, 200);
  const events = parseSseText(await response.text());
  const done = events.find(e => e.event === 'done');
  assert.ok(done, 'active long Responses stream must complete without idle timeout');
  assert.equal(done.data.reasoning, 'r1 r2 ');
  assert.equal(done.data.content, 'part1 part2!');
  assert.ok(done.data.timing.durationMs >= 200);
});

test('complete aborts with 504 when silence exceeds idleTimeoutMs and empty Responses events do not reset timer', async t => {
  // Case 1: consecutive silence after initial content (SSE mode)
  const silentReq = await start(t, {
    idleTimeoutMs: 90,
    fetch: async (_url, init) => delayedRespSse([
      { waitMs: 10, event: respCreated() },
      { waitMs: 5, event: respTextAdded(0) },
      { waitMs: 5, event: respTextDelta('started', 0) },
      { waitMs: 300, event: respTextDelta('too late', 0) },
      { waitMs: 5, event: respCompleted() },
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

  // Case 2: response.in_progress and empty deltas every 25ms must NOT reset 90ms idle timer
  const keepaliveReq = await start(t, {
    idleTimeoutMs: 90,
    fetch: async (_url, init) => delayedRespSse([
      { waitMs: 20, event: respCreated() },
      { waitMs: 25, event: respInProgress() },
      { waitMs: 25, event: respTextAdded(0) },
      { waitMs: 25, event: respTextDelta('', 0) },
      { waitMs: 25, event: respInProgress() },
      { waitMs: 25, event: respTextDelta('never reached', 0) },
      { waitMs: 5, event: respCompleted() },
    ], init.signal),
  });
  const jsonRes = await keepaliveReq('/v1/complete', {
    model: deepseek,
    messages: [{ role: 'user', content: 'empty frames' }],
  });
  assert.equal(jsonRes.status, 504);
  assert.deepEqual(await jsonRes.json(), { error: 'deadline_exceeded' });
});

test('complete discards text and tool data when upstream Responses stream ends before response.completed', async t => {
  const request = await start(t, { fetch: async () => respSse(
    respCreated(),
    respTextAdded(0),
    respTextDelta('partial content', 0),
    respToolAdded(1, 'partial', 'submit_analysis'),
    respToolArgsDelta(1, '{"confidence":90}', 'fc_partial'),
    // Intentionally missing response.completed!
  ) });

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
        return simpleToolResp('sub', 'submit_strategy_plan', { bias: 'hold', confidence: 70, summary: 'hold' });
      }
      return simpleTextResp('fast ok');
    },
    callbackFetch: async () => Response.json({ passed: true, terminate: true, plan: { bias: 'hold' } }),
  });

  const firstStrategic = request('/v1/agent/strategic', strategy);
  await strategicRunning;

  const secondStrategic = await request('/v1/agent/strategic', strategy);
  assert.equal(secondStrategic.status, 503);
  assert.deepEqual(await secondStrategic.json(), { error: 'busy', pool: 'strategic' });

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

test('strategic corrects a rejected proposal over OpenAI Responses and returns the Python-approved plan only', async t => {
  let turns = 0;
  const callbacks = [];
  const accepted = { plan_id: 'plan-demo', bias: 'hold', confidence: 72 };
  const request = await start(t, {
    fetch: async (resource, init) => {
      assert.equal(String(resource), 'https://gateway.invalid/v1/responses');
      const body = JSON.parse(init.body);
      assert.equal(body.model, strategic);
      assert.equal(body.max_output_tokens, 32768);
      assert.deepEqual(body.reasoning, { effort: 'max', summary: 'auto' });
      assert.ok(!body.tools.some(entry => entry.name.includes('order')));
      assert.ok(!body.tools.some(entry => entry.name === 'run_arbitration_specialist'));
      turns += 1;
      if (turns === 1) {
        return simpleToolResp('memory', 'get_strategy_memory', {});
      }
      if (turns === 3) {
        assert.ok(body.input.some(item => item.type === 'function_call_output' && /TP2 R:R/.test(String(item.output))));
      }
      assert.ok(turns < 4, 'validated submission should end the loop');
      return simpleToolResp(`submit${turns}`, 'submit_strategy_plan', {
        active_plan_status: 'invalidate',
        bias: 'hold', confidence: 72, summary: 'Wait for confirmation',
      });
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

test('strategic honors per-turn idle watchdog and bounds unsubmitted turns on Responses protocol', async t => {
  let turns = 0;
  const request = await start(t, { maxTurns: 2, fetch: async () => {
    turns += 1;
    return simpleTextResp('I have not submitted a plan');
  } });
  const unsubmitted = await request('/v1/agent/strategic', strategy);
  assert.equal(unsubmitted.status, 422);
  assert.equal((await unsubmitted.json()).error, 'strategy_not_submitted');
  assert.equal(turns, 2);

  // Active slow Responses streaming turn succeeds even when total duration > idleTimeoutMs
  const slowActive = await start(t, {
    idleTimeoutMs: 120,
    fetch: (_url, init) => delayedRespSse([
      { waitMs: 10, event: respCreated() },
      { waitMs: 20, event: respReasoningAdded(0) },
      { waitMs: 45, event: respReasoningDelta('thinking 1 ', 0) },
      { waitMs: 45, event: respReasoningDelta('thinking 2 ', 0) },
      { waitMs: 10, event: respReasoningDone('thinking 1 thinking 2 ', 0) },
      { waitMs: 20, event: respToolAdded(1, 'sub1', 'submit_strategy_plan') },
      { waitMs: 45, event: respToolArgsDelta(1, '{"bias":"hold",', 'fc_sub1') },
      { waitMs: 45, event: respToolArgsDelta(1, '"confidence":75,"summary":"ok"}', 'fc_sub1') },
      { waitMs: 10, event: respToolDone(1, 'sub1', '{"bias":"hold","confidence":75,"summary":"ok"}', 'submit_strategy_plan') },
      { waitMs: 10, event: respCompleted() },
    ], init.signal),
    callbackFetch: async () => Response.json({ passed: true, terminate: true, plan: { bias: 'hold', confidence: 75 } }),
  });
  const slowRes = await slowActive('/v1/agent/strategic', strategy);
  assert.equal(slowRes.status, 200);
  assert.equal((await slowRes.json()).terminate, true);

  const idleDeadline = await start(t, {
    idleTimeoutMs: 70,
    fetch: (_url, init) => new Promise((_resolve, reject) => {
      init.signal.addEventListener('abort', () => reject(init.signal.reason), { once: true });
    }),
  });
  assert.equal((await idleDeadline('/v1/agent/strategic', strategy)).status, 504);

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
    fetch: async () => respSse(
      respCreated(),
      respReasoningAdded(0),
      respReasoningDelta('r', 0),
      respReasoningDone('r', 0),
      respTextAdded(1),
      respTextDelta('ok', 1),
      respTextDone('ok', 1),
      respCompleted(),
    ),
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
      const submitTool = body.tools.find(entry => entry.name === 'submit_strategy_plan');
      assert.deepEqual(submitTool.parameters.properties.active_plan_status.enum, ['keep', 'invalidate', 'none']);
      return simpleToolResp('keep1', 'submit_strategy_plan', {
        active_plan_status: 'keep',
        bias: 'buy',
        confidence: 80,
        summary: 'Active plan thesis still holds',
      });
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

test('strategic mounts extra_tools and system_prompt_appendix, dispatches strategy-tools, and rejects unsafe tools', async t => {
  const callbacks = [];
  let turn = 0;
  const accepted = { plan_id: 'plan-skill', bias: 'sell', confidence: 84 };
  const extraTools = [
    {
      name: 'load_skill',
      description: 'Load strategy skill instructions',
      parameters: {
        type: 'object',
        additionalProperties: false,
        required: ['names'],
        properties: { names: { type: 'array', items: { type: 'string' } } },
      },
    },
    {
      name: 'scan_harmonic_patterns',
      description: 'Scan forming harmonic patterns',
      parameters: {
        type: 'object',
        additionalProperties: false,
        properties: { timeframes: { type: 'array', items: { type: 'string' } } },
      },
    },
  ];

  const request = await start(t, {
    fetch: async (_resource, init) => {
      const body = JSON.parse(init.body);
      const sysItem = body.input.find(m => m.role === 'system');
      assert.ok(String(sysItem?.content || '').includes('SKILL_FRAMEWORK_MARKER'));
      assert.ok(body.tools.some(entry => entry.name === 'load_skill'));
      assert.ok(body.tools.some(entry => entry.name === 'scan_harmonic_patterns'));
      assert.ok(!body.tools.some(entry => entry.name.includes('order')));
      turn += 1;
      if (turn === 1) {
        return respSse(
          respCreated(),
          respToolAdded(0, 'sk1', 'load_skill'),
          respToolDone(0, 'sk1', JSON.stringify({ names: ['harmonic-patterns'] }), 'load_skill'),
          respToolAdded(1, 'hm1', 'scan_harmonic_patterns'),
          respToolDone(1, 'hm1', JSON.stringify({ timeframes: ['H1'] }), 'scan_harmonic_patterns'),
          respCompleted(),
        );
      }
      return simpleToolResp('sub1', 'submit_strategy_plan', {
        active_plan_status: 'none',
        bias: 'sell',
        confidence: 84,
        summary: 'Bearish Bat PRZ ambush',
      });
    },
    callbackFetch: async (url, init) => {
      const path = new URL(url).pathname;
      const { input, ...scope } = JSON.parse(init.body);
      const { prompt: _prompt, ...expectedScope } = strategy;
      assert.deepEqual(scope, expectedScope, 'extra_tools/appendix must not leak into callback scope');
      callbacks.push({ path, input });
      if (path === '/_internal/pi/strategy-tools/load_skill') {
        return Response.json({ ok: true, skills: { 'harmonic-patterns': { instructions: 'Use PRZ' } } });
      }
      if (path === '/_internal/pi/strategy-tools/scan_harmonic_patterns') {
        return Response.json({ ok: true, registered_structure_ids: ['H1_FORMING_BAT_1_SL'] });
      }
      assert.equal(path, '/_internal/pi/submit-strategy-plan');
      return Response.json({ passed: true, terminate: true, plan: accepted });
    },
  });

  const res = await request('/v1/agent/strategic', {
    ...strategy,
    system_prompt_appendix: '## Skill: strategic-framework\nSKILL_FRAMEWORK_MARKER',
    extra_tools: extraTools,
  });
  assert.equal(res.status, 200);
  assert.deepEqual(await res.json(), { plan: accepted, terminate: true });
  assert.deepEqual(
    callbacks.map(c => c.path).sort(),
    [
      '/_internal/pi/strategy-tools/load_skill',
      '/_internal/pi/strategy-tools/scan_harmonic_patterns',
      '/_internal/pi/submit-strategy-plan',
    ],
  );

  for (const badTools of [
    [{ name: 'place_order_tool', description: 'bad', parameters: { type: 'object', properties: {} } }],
    [{ name: 'get_market_structure', description: 'dup', parameters: { type: 'object', properties: {} } }],
  ]) {
    const badRes = await request('/v1/agent/strategic', { ...strategy, extra_tools: badTools });
    assert.equal(badRes.status, 400);
  }
});

test('strategic submit_strategy_plan forwards gate_trigger_price and gate_trigger_mode to python validator', async t => {
  let receivedInput = null;
  const approved = {
    plan_id: 'plan-gate',
    bias: 'buy',
    confidence: 86,
    gate_trigger_price: 3754.0,
    gate_trigger_mode: 'touch',
  };
  const request = await start(t, {
    fetch: async () => simpleToolResp('sub_gate', 'submit_strategy_plan', {
      active_plan_status: 'none',
      bias: 'buy',
      confidence: 86,
      summary: '前提守3686，摸到3754看3774-3791',
      entry_zone_low: 3748.0,
      entry_zone_high: 3754.0,
      stop_loss: 3685.0,
      take_profit_1: 3825.0,
      take_profit_2: 3865.0,
      invalidation_price: 3685.0,
      allowed_order_types: ['MARKET', 'BUY_LIMIT'],
      sl_basis: 'H1_STEP_UP_PREMISE @ 3686.0',
      tp_basis: 'H1_STEP_UP_Z2_HIGH @ 3825.0 / H1_STEP_UP_Z3_HIGH @ 3865.0',
      conditions: '摸到3754后回踩确认入场',
      gate_trigger_price: 3754.0,
      gate_trigger_mode: 'touch',
    }),
    callbackFetch: async (url, init) => {
      if (new URL(url).pathname === '/_internal/pi/submit-strategy-plan') {
        receivedInput = JSON.parse(init.body).input;
        return Response.json({ passed: true, terminate: true, plan: approved });
      }
      return Response.json({});
    },
  });

  const res = await request('/v1/agent/strategic', strategy);
  assert.equal(res.status, 200);
  assert.deepEqual(await res.json(), { plan: approved, terminate: true });
  assert.equal(receivedInput.gate_trigger_price, 3754.0);
  assert.equal(receivedInput.gate_trigger_mode, 'touch');
});

test('strategic returns reasoning trace, toolCalls, usage and timing when include_trace is true', async t => {
  let turnIdx = 0;
  const approved = { plan_id: 'plan-traced', bias: 'buy', confidence: 84 };
  const request = await start(t, {
    fetch: async () => {
      turnIdx += 1;
      if (turnIdx === 1) {
        return simpleToolResp('mem_1', 'get_strategy_memory', {});
      }
      return simpleToolResp('sub_2', 'submit_strategy_plan', {
        active_plan_status: 'none',
        bias: 'buy',
        confidence: 84,
        summary: 'H1 pullback confirmed',
      });
    },
    callbackFetch: async url => {
      const path = new URL(url).pathname;
      if (path === '/_internal/pi/memory') return Response.json({ formatted: 'Recent wins' });
      return Response.json({ passed: true, terminate: true, plan: approved });
    },
  });

  const res = await request('/v1/agent/strategic', { ...strategy, include_trace: true });
  assert.equal(res.status, 200);
  const data = await res.json();
  assert.deepEqual(data.plan, approved);
  assert.equal(data.terminate, true);
  assert.equal(data.trace.turns, 2);
  assert.equal(data.trace.toolCalls.length, 2);
  assert.equal(data.trace.toolCalls[0].tool, 'get_strategy_memory');
  assert.equal(data.trace.toolCalls[1].tool, 'submit_strategy_plan');
  assert.ok(typeof data.timing.durationMs === 'number');
  assert.ok(typeof data.usage.totalTokens === 'number');
});

test('chat-completions fast model uses /v1/chat/completions SSE, separates reasoning/content, translates json_schema and thinking, and extracts usage', async t => {
  const seen = [];
  const request = await start(t, {
    modelIds: [strategic, deepseek, deepseek1214],
    chatCompletionsModels: [deepseek1214],
    fetch: async (resource, init) => {
      seen.push({ url: String(resource), body: JSON.parse(init.body) });
      return chatSse([
        chatChunk({ role: 'assistant', content: '' }),
        chatChunk({ content: '', reasoning_content: 'step-1 ' }),
        chatChunk({ content: '', reasoning_content: 'step-2 ' }),
        chatChunk({ content: '<th' }),
        chatChunk({ content: 'ink>tag-reason</thi' }),
        chatChunk({ content: 'nk>{"bias":"bullish","confidence":91}' }),
        chatChunk({}, { finishReason: 'stop' }),
        chatChunk(null, {
          usage: {
            prompt_tokens: 120,
            completion_tokens: 24,
            total_tokens: 144,
            prompt_tokens_details: { cached_tokens: 40 },
            completion_tokens_details: { reasoning_tokens: 10 },
          },
        }),
      ]);
    },
  });

  const res = await request('/v1/complete', {
    model: deepseek1214,
    messages: [
      { role: 'system', content: 'Return strict JSON.' },
      { role: 'user', content: 'Analyze XAUUSD.' },
    ],
    text: {
      format: {
        type: 'json_schema',
        name: 'technical_analysis',
        strict: true,
        schema: {
          type: 'object',
          additionalProperties: false,
          required: ['bias', 'confidence'],
          properties: { bias: { type: 'string' }, confidence: { type: 'integer' } },
        },
      },
    },
    thinking: { type: 'disabled' },
    max_output_tokens: 2048,
    prompt_cache_key: 'gold-analysis',
    stream: true,
  });

  assert.equal(res.status, 200);
  const events = parseSseText(await res.text());
  const reasoningDeltas = events.filter(e => e.event === 'reasoning').map(e => e.data.delta).join('');
  const contentDeltas = events.filter(e => e.event === 'content').map(e => e.data.delta).join('');
  const done = events.find(e => e.event === 'done');

  assert.equal(reasoningDeltas, 'step-1 step-2 tag-reason');
  assert.equal(contentDeltas, '{"bias":"bullish","confidence":91}');
  assert.ok(done);
  assert.equal(done.data.reasoning, 'step-1 step-2 tag-reason');
  assert.equal(done.data.content, '{"bias":"bullish","confidence":91}');
  assert.equal(done.data.stopReason, 'stop');
  assert.equal(done.data.usage.inputTokens, 120);
  assert.equal(done.data.usage.outputTokens, 24);
  assert.equal(done.data.usage.cacheReadTokens, 40);
  assert.equal(done.data.usage.reasoningTokens, 10);
  assert.equal(done.data.usage.totalTokens, 144);
  assert.equal(done.data.rawUsage.completion_tokens, 24);

  assert.equal(seen[0].url, 'https://gateway.invalid/v1/chat/completions');
  assert.deepEqual(seen[0].body.messages, [
    { role: 'system', content: 'Return strict JSON.' },
    { role: 'user', content: 'Analyze XAUUSD.' },
  ]);
  assert.equal(seen[0].body.max_tokens, 2048);
  assert.equal(seen[0].body.max_completion_tokens, undefined);
  assert.equal(seen[0].body.store, undefined);
  assert.equal(seen[0].body.text, undefined);
  assert.equal(seen[0].body.reasoning, undefined);
  assert.equal(seen[0].body.reasoning_effort, undefined);
  assert.deepEqual(seen[0].body.thinking, { type: 'disabled' });
  assert.equal(seen[0].body.prompt_cache_key, 'gold-analysis');
  assert.deepEqual(seen[0].body.stream_options, { include_usage: true });
  assert.deepEqual(seen[0].body.response_format, {
    type: 'json_schema',
    json_schema: {
      name: 'technical_analysis',
      strict: true,
      schema: {
        type: 'object',
        additionalProperties: false,
        required: ['bias', 'confidence'],
        properties: { bias: { type: 'string' }, confidence: { type: 'integer' } },
      },
    },
  });
});

test('chat-completions fast model supports patrol_decision tool_choice and lowest-index valid tool selection', async t => {
  let upstream;
  const patrolSchema = {
    type: 'object',
    properties: {
      action: { type: 'string', enum: ['HOLD', 'ENTER'] },
      entry_price: { type: 'number' },
    },
    required: ['action'],
  };

  const request = await start(t, {
    modelIds: [strategic, deepseek, deepseek1214],
    chatCompletionsModels: [deepseek1214],
    fetch: async (resource, init) => {
      assert.equal(String(resource), 'https://gateway.invalid/v1/chat/completions');
      upstream = JSON.parse(init.body);
      return chatSse([
        chatChunk({ role: 'assistant', content: '' }),
        // Index 2 (higher index) arrives before index 1 (valid) and index 0 (malformed JSON)
        chatChunk({
          content: '',
          tool_calls: [{ index: 2, id: 'call_late', type: 'function', function: { name: 'patrol_decision', arguments: '{"action":"ENTER"}' } }],
        }),
        chatChunk({
          content: '',
          tool_calls: [{ index: 0, id: 'call_bad', type: 'function', function: { name: 'patrol_decision', arguments: '{"action":' } }],
        }),
        chatChunk({
          content: '',
          tool_calls: [{ index: 1, id: 'call_best', type: 'function', function: { name: 'patrol_decision', arguments: '' } }],
        }),
        chatChunk({
          content: '',
          tool_calls: [{ index: 1, type: 'function', function: { arguments: '{"action":"HOLD",' } }],
        }),
        chatChunk({
          content: '',
          tool_calls: [{ index: 1, type: 'function', function: { arguments: '"entry_price":3750.5}' } }],
        }),
        chatChunk({}, { finishReason: 'tool_calls' }),
        chatChunk(null, { usage: { prompt_tokens: 80, completion_tokens: 12, total_tokens: 92 } }),
      ]);
    },
  });

  const res = await request('/v1/complete', {
    model: deepseek1214,
    messages: [{ role: 'system', content: 'Patrol rules' }, { role: 'user', content: 'Check bar' }],
    tools: [{ name: 'patrol_decision', description: 'Output decision', parameters: patrolSchema }],
    tool_choice: { type: 'function', name: 'patrol_decision' },
    thinking: { type: 'disabled' },
    stream: true,
  });

  assert.equal(res.status, 200);
  const events = parseSseText(await res.text());
  assert.ok(events.some(e => e.event === 'tool_call'));
  const done = events.find(e => e.event === 'done');
  assert.ok(done);
  assert.equal(done.data.stopReason, 'toolUse');
  assert.deepEqual(done.data.toolUse, {
    id: 'call_best',
    name: 'patrol_decision',
    input: { action: 'HOLD', entry_price: 3750.5 },
  });
  assert.equal(done.data.usage.inputTokens, 80);
  assert.equal(done.data.usage.outputTokens, 12);

  assert.deepEqual(upstream.tools[0], {
    type: 'function',
    function: {
      name: 'patrol_decision',
      description: 'Output decision',
      parameters: patrolSchema,
    },
  });
  assert.deepEqual(upstream.tool_choice, {
    type: 'function',
    function: { name: 'patrol_decision' },
  });
  assert.deepEqual(upstream.thinking, { type: 'disabled' });
});

test('chat-completions idle watchdog resets on real deltas, rejects empty keepalives/stalls with 504, and rejects truncated streams with 502', async t => {
  const activeReq = await start(t, {
    modelIds: [strategic, deepseek, deepseek1214],
    chatCompletionsModels: [deepseek1214],
    idleTimeoutMs: 120,
    fetch: async (_url, init) => delayedChatSse([
      { waitMs: 10, chunk: chatChunk({ role: 'assistant', content: '' }) },
      { waitMs: 45, chunk: chatChunk({ content: '', reasoning_content: 'r1 ' }) },
      { waitMs: 45, chunk: chatChunk({ content: '', reasoning_content: 'r2' }) },
      { waitMs: 45, chunk: chatChunk({ content: 'ok ' }) },
      { waitMs: 45, chunk: chatChunk({ content: 'done' }) },
      { waitMs: 10, chunk: chatChunk({}, { finishReason: 'stop' }) },
    ], init.signal),
  });
  const activeRes = await activeReq('/v1/complete', {
    model: deepseek1214,
    messages: [{ role: 'user', content: 'slow chat stream' }],
    stream: true,
  });
  assert.equal(activeRes.status, 200);
  const activeEvents = parseSseText(await activeRes.text());
  const activeDone = activeEvents.find(e => e.event === 'done');
  assert.ok(activeDone, 'active Chat Completions stream exceeding idleTimeoutMs total must succeed');
  assert.equal(activeDone.data.reasoning, 'r1 r2');
  assert.equal(activeDone.data.content, 'ok done');
  assert.ok(activeDone.data.timing.durationMs >= 180);

  const emptyFramesReq = await start(t, {
    modelIds: [strategic, deepseek, deepseek1214],
    chatCompletionsModels: [deepseek1214],
    idleTimeoutMs: 90,
    fetch: async (_url, init) => delayedChatSse([
      { waitMs: 20, chunk: chatChunk({ role: 'assistant', content: '' }) },
      { waitMs: 25, chunk: chatChunk({ content: '' }) },
      { waitMs: 25, chunk: chatChunk({ content: '', reasoning_content: '' }) },
      { waitMs: 25, chunk: chatChunk({ content: '' }) },
      { waitMs: 25, chunk: chatChunk({ content: 'too late' }) },
      { waitMs: 5, chunk: chatChunk({}, { finishReason: 'stop' }) },
    ], init.signal),
  });
  const stalledRes = await emptyFramesReq('/v1/complete', {
    model: deepseek1214,
    messages: [{ role: 'user', content: 'empty frames' }],
  });
  assert.equal(stalledRes.status, 504);
  assert.deepEqual(await stalledRes.json(), { error: 'deadline_exceeded' });

  const truncatedReq = await start(t, {
    modelIds: [strategic, deepseek, deepseek1214],
    chatCompletionsModels: [deepseek1214],
    fetch: async () => chatSse([
      chatChunk({ role: 'assistant', content: '' }),
      chatChunk({ content: 'partial' }),
    ], { includeDone: false }),
  });
  const truncatedRes = await truncatedReq('/v1/complete', {
    model: deepseek1214,
    messages: [{ role: 'user', content: 'truncated' }],
  });
  assert.equal(truncatedRes.status, 502);
  assert.deepEqual(await truncatedRes.json(), { error: 'upstream_completion_failed', stopReason: 'error' });
});

test('strategic qwen4-max and Responses fallback model always stay on /v1/responses even when chatCompletionsModels includes strategic', async t => {
  const urls = [];
  const request = await start(t, {
    modelIds: [strategic, deepseek, deepseek1214],
    chatCompletionsModels: [strategic, deepseek1214],
    fetch: async (resource, init) => {
      const url = String(resource);
      const body = JSON.parse(init.body);
      urls.push({ model: body.model, url });
      if (url.endsWith('/chat/completions')) {
        return chatSse([
          chatChunk({ content: 'chat-ok' }),
          chatChunk({}, { finishReason: 'stop' }),
        ]);
      }
      if (body.tools?.some(entry => entry.name === 'submit_strategy_plan')) {
        return simpleToolResp('s1', 'submit_strategy_plan', {
          active_plan_status: 'none',
          bias: 'hold',
          confidence: 70,
          summary: 'Hold via Responses',
        });
      }
      return simpleTextResp('resp-ok');
    },
    callbackFetch: async () => Response.json({ passed: true, terminate: true, plan: { bias: 'hold', confidence: 70 } }),
  });

  const strategicAgentRes = await request('/v1/agent/strategic', strategy);
  assert.equal(strategicAgentRes.status, 200);

  const strategicCompRes = await request('/v1/complete', {
    model: strategic,
    messages: [{ role: 'user', content: 'hi' }],
  });
  assert.equal(strategicCompRes.status, 200);
  assert.equal((await strategicCompRes.json()).content, 'resp-ok');

  const fallbackCompRes = await request('/v1/complete', {
    model: deepseek,
    messages: [{ role: 'user', content: 'hi' }],
  });
  assert.equal(fallbackCompRes.status, 200);
  assert.equal((await fallbackCompRes.json()).content, 'resp-ok');

  const fastCompRes = await request('/v1/complete', {
    model: deepseek1214,
    messages: [{ role: 'user', content: 'hi' }],
  });
  assert.equal(fastCompRes.status, 200);
  assert.equal((await fastCompRes.json()).content, 'chat-ok');

  assert.deepEqual(urls, [
    { model: strategic, url: 'https://gateway.invalid/v1/responses' },
    { model: strategic, url: 'https://gateway.invalid/v1/responses' },
    { model: deepseek, url: 'https://gateway.invalid/v1/responses' },
    { model: deepseek1214, url: 'https://gateway.invalid/v1/chat/completions' },
  ]);
});
