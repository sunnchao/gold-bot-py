import assert from 'node:assert/strict';
import { randomBytes } from 'node:crypto';
import { once } from 'node:events';
import { test } from 'node:test';
import { createPiServer } from '../src/server.mjs';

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

const testSecret = randomBytes(32).toString('hex');
const settings = {
  baseUrl: 'https://gateway.invalid/v1', apiKey: 'offline-key', modelIds: [strategic, deepseek],
  callbackBaseUrl: 'http://backend.invalid:8000',
  completionTimeoutMs: 3000, strategicTimeoutMs: 3000, maxRetries: 0,
};

async function start(t, options) {
  const server = createPiServer({ ...settings, sharedSecret: testSecret, ...options });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  t.after(() => {
    server.closeAllConnections();
    return new Promise(resolve => server.close(resolve));
  });
  return (path, body) => fetch(`http://127.0.0.1:${server.address().port}${path}`, {
    method: 'POST', body: JSON.stringify(body), headers: { 'content-type': 'application/json' },
    signal: AbortSignal.timeout(6000),
  });
}

test('complete preserves the schema, chooses the lowest valid stream index, and reports full input usage', async t => {
  let upstream;
  const request = await start(t, { fetch: async (resource, init) => {
    assert.equal(String(resource), 'https://gateway.invalid/v1/chat/completions');
    assert.equal(new Headers(init.headers).get('authorization'), 'Bearer offline-key');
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
  assert.deepEqual(result.toolUse, { id: 'first', name: 'submit_analysis', input: { confidence: 80 } });
  assert.equal(result.usage.inputTokens, 100);
  assert.equal(result.usage.cacheReadTokens, 25);
  assert.equal(result.rawUsage.completion_tokens, 14);
  assert.deepEqual(upstream.messages, completion.messages);
  assert.deepEqual(upstream.tools[0].function.parameters, schema);
  assert.deepEqual(upstream.tool_choice, { type: 'function', function: { name: 'submit_analysis' } });
  assert.deepEqual(upstream.thinking, { type: 'enabled' });
  assert.equal(upstream.reasoning_effort, 'max');
  assert.equal(upstream.max_tokens, 32768);
  assert.equal(upstream.prompt_cache_key, 'gold-analysis');
});

test('complete maps tool choice and DeepSeek settings without allowing gateway overrides', async t => {
  const seen = [];
  const request = await start(t, { fetch: async (_resource, init) => {
    seen.push(JSON.parse(init.body));
    return sse(chunk({ content: 'done' }, 'stop'));
  } });
  for (const [input, expected] of [['auto', 'auto'], ['none', 'none'], ['any', 'required']]) {
    const response = await request('/v1/complete', {
      ...completion, model: deepseek, tool_choice: { type: input }, thinking: { type: 'enabled' },
    });
    assert.equal(response.status, 200);
    assert.equal(seen.at(-1).tool_choice, expected);
    assert.deepEqual(seen.at(-1).thinking, { type: 'disabled' });
    assert.equal(seen.at(-1).reasoning_effort, 'max');
    assert.equal(seen.at(-1).prompt_cache_key, undefined);
  }
  for (const invalid of [{ ...completion, baseUrl: 'https://other.invalid' }, { ...completion, model: 'unknown' }]) {
    assert.equal((await request('/v1/complete', invalid)).status, 400);
  }
  assert.equal(seen.length, 3);
});

test('complete discards text and tool data when the upstream stream terminates early', async t => {
  const request = await start(t, { fetch: async () => sse(chunk({
    content: 'partial content', tool_calls: [tool(0, 'partial', '{"confidence":90}')],
  })) });
  const response = await request('/v1/complete', completion);
  assert.equal(response.status, 502);
  assert.deepEqual(await response.json(), { error: 'upstream_completion_failed', stopReason: 'error' });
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
      turns += 1;
      if (turns === 1) {
        return sse(chunk({ tool_calls: [tool(0, 'memory', '{}', 'get_strategy_memory')] }, 'tool_calls'));
      }
      if (turns === 3) {
        assert.ok(body.messages.some(message => message.role === 'tool' && /TP2 R:R/.test(message.content)));
      }
      assert.ok(turns < 4, 'validated submission should end the loop');
      return sse(chunk({ tool_calls: [tool(0, `submit${turns}`, JSON.stringify({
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

test('strategic times out and bounds unsubmitted turns', async t => {
  let turns = 0;
  const request = await start(t, { maxTurns: 2, fetch: async () => {
    turns += 1;
    return sse(chunk({ content: 'I have not submitted a plan' }, 'stop'));
  } });
  const unsubmitted = await request('/v1/agent/strategic', strategy);
  assert.equal(unsubmitted.status, 422);
  assert.equal((await unsubmitted.json()).error, 'strategy_not_submitted');
  assert.equal(turns, 2);

  const deadline = await start(t, { strategicTimeoutMs: 60, fetch: (_url, init) => new Promise((_resolve, reject) => {
    init.signal.addEventListener('abort', () => reject(init.signal.reason), { once: true });
  }) });
  assert.equal((await deadline('/v1/agent/strategic', strategy)).status, 504);
});
