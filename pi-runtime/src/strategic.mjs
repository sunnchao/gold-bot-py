import { Agent } from '@earendil-works/pi-agent-core';
import {
  createIdleWatchdog,
  DEFAULT_IDLE_TIMEOUT_MS,
  hasProviderEventActivity,
  isObject,
  STRATEGIC_MODEL,
} from './completion.mjs';

const readTools = [
  ['get_market_structure', 'market-context', 'Read the closed market structure and named candidate levels.'],
  ['get_strategy_memory', 'memory', 'Read recent reviews and trade outcomes.'],
  ['get_live_state', 'live-state', 'Read current exposure, pending orders and economic event windows.'],
  ['run_technical_specialist', 'specialists/technical', 'Request technical analysis.'],
  ['run_sr_specialist', 'specialists/sr', 'Request support and resistance analysis.'],
  ['run_risk_specialist', 'specialists/risk', 'Request a read-only risk assessment.'],
];

const submission = {
  type: 'object',
  additionalProperties: false,
  required: ['bias', 'confidence', 'summary'],
  properties: {
    active_plan_status: {
      enum: ['keep', 'invalidate', 'none'],
      description: 'When an active plan exists, set keep if it remains valid or invalidate if invalidated; set none when no active plan exists.',
    },
    bias: { enum: ['buy', 'sell', 'hold'] },
    confidence: { type: 'integer', minimum: 0, maximum: 100 },
    summary: { type: 'string', minLength: 1, maxLength: 300 },
    entry_zone_low: { type: 'number' },
    entry_zone_high: { type: 'number' },
    stop_loss: { type: 'number' },
    take_profit_1: { type: 'number' },
    take_profit_2: { type: 'number' },
    invalidation_price: { type: 'number' },
    allowed_order_types: { type: 'array', items: { enum: ['MARKET', 'BUY_LIMIT', 'SELL_LIMIT', 'BUY_STOP', 'SELL_STOP'] } },
    sl_basis: { type: 'string', description: 'Candidate structure ID and its quoted price.' },
    tp_basis: { type: 'string', description: 'Candidate structure IDs and quoted prices for both targets.' },
    conditions: { type: 'string', description: 'Closed-candle confirmations and invalidation conditions.' },
    gate_trigger_price: {
      type: 'number',
      description: 'Optional prerequisite gate price that market must touch or close beyond before patrol unlocks entry.',
    },
    gate_trigger_mode: {
      enum: ['touch', 'close_beyond'],
      description: 'How gate_trigger_price unlocks entry: touch (wick high/low reaches gate) or close_beyond (patrol bar close crosses gate).',
    },
  },
};

const builtinToolNames = new Set([...readTools.map(([name]) => name), 'submit_strategy_plan']);

const systemPrompt = `You review a single symbol and never place, modify or cancel orders.
Read market structure and live exposure before proposing a directional plan. The specialist tools and strategy skill tools can run in parallel.
Ignore account unrealized floating loss or equity drawdown; judge setups solely on market structure, technical context, and R:R.
When an active plan is provided, first judge whether its thesis and structure remain valid (within its 3-trading-day hard limit):
- If still valid, call submit_strategy_plan with active_plan_status="keep", bias matching the active plan, confidence, and summary explaining why it stays valid.
- If invalidated, call submit_strategy_plan with active_plan_status="invalidate" and submit the replacement plan (or bias="hold" if no valid setup exists).
Use absolute prices supported by the market structure IDs (including structure IDs registered by strategy scan tools). Quote the ID and its exact price for each stop or target basis.
A stop must lie beyond the referenced structure. The two targets must match candidate structural levels.
Never derive SL or TP from ATR, fixed points, percentages or rounding. At the midpoint and the worst entry edge,
TP1 must achieve at least 1.0R and TP2 at least 1.5R. Propose hold when there is no valid setup.
Submit with submit_strategy_plan. If Python rejects it, correct the proposal or submit hold. Use the submit tool on its own.`;

function validExtraTools(extraTools) {
  if (extraTools === undefined) return true;
  if (!Array.isArray(extraTools) || extraTools.length > 16) return false;
  const seen = new Set();
  for (const item of extraTools) {
    if (!isObject(item)) return false;
    const { name, description, parameters } = item;
    if (typeof name !== 'string' || !/^[\w-]{1,64}$/.test(name)) return false;
    if (name.toLowerCase().includes('order') || builtinToolNames.has(name) || seen.has(name)) return false;
    if (typeof description !== 'string' || description.length > 1000) return false;
    if (!isObject(parameters) || parameters.type !== 'object') return false;
    seen.add(name);
  }
  return true;
}

export function validStrategicRequest(body) {
  if (!isObject(body)) return false;
  const required = ['account_id', 'symbol', 'timeframe', 'bar_time', 'run_id', 'prompt'];
  const allowed = new Set([...required, 'system_prompt_appendix', 'extra_tools', 'include_trace']);
  if (!required.every(key => Object.hasOwn(body, key))) return false;
  if (Object.keys(body).some(key => !allowed.has(key))) return false;
  if (body.include_trace !== undefined && typeof body.include_trace !== 'boolean') {
    return false;
  }
  if (body.system_prompt_appendix !== undefined
    && (typeof body.system_prompt_appendix !== 'string' || body.system_prompt_appendix.length > 32000)) {
    return false;
  }
  if (!validExtraTools(body.extra_tools)) return false;
  return typeof body.account_id === 'string' && body.account_id.length > 0 && body.account_id.length <= 128
    && typeof body.symbol === 'string' && body.symbol.length > 0 && body.symbol.length <= 32
    && ['H1', 'H4', 'D1'].includes(body.timeframe)
    && Number.isSafeInteger(body.bar_time) && body.bar_time > 0
    && typeof body.run_id === 'string' && /^[\w#.\-]{1,128}$/.test(body.run_id)
    && typeof body.prompt === 'string' && body.prompt.length > 0;
}

export async function strategic(
  gateway,
  body,
  { callbackBaseUrl, sharedSecret, callbackFetch, maxTurns, idleTimeoutMs = DEFAULT_IDLE_TIMEOUT_MS },
  signal,
) {
  const {
    prompt,
    system_prompt_appendix: systemPromptAppendix,
    extra_tools: extraTools = [],
    include_trace: _includeTrace,
    ...scope
  } = body;
  const startedAt = Date.now();
  let firstContentAt = null;
  let approvedPlan;
  let turns = 0;
  let stopReason;
  let timedOut = false;
  const reasoningParts = [];
  const toolCalls = [];
  const usageTotals = {
    inputTokens: 0,
    outputTokens: 0,
    cacheReadTokens: 0,
    totalTokens: 0,
  };

  function recordToolCall(name, toolStartedAt, ok, errorMsg = '') {
    if (toolCalls.length >= 48) return;
    const item = {
      tool: name,
      durationMs: Math.max(0, Date.now() - toolStartedAt),
      ok,
    };
    if (!ok && errorMsg) item.error = String(errorMsg).slice(0, 240);
    toolCalls.push(item);
  }

  async function callBackend(path, input, toolSignal) {
    const callbackSignal = toolSignal ? AbortSignal.any([signal, toolSignal]) : signal;
    const response = await callbackFetch(new URL(`/_internal/pi/${path}`, callbackBaseUrl), {
      method: 'POST', redirect: 'error', signal: callbackSignal,
      headers: { 'content-type': 'application/json', 'x-pi-runtime-secret': sharedSecret },
      body: JSON.stringify({ ...scope, input }),
    });
    callbackSignal.throwIfAborted();
    if (!response.ok && response.status !== 422) throw new Error('Python callback unavailable');
    return response.json();
  }

  const tools = readTools.map(([name, path, description]) => ({
    name, label: name, description,
    parameters: { type: 'object', properties: {}, additionalProperties: false },
    async execute(_id, input, toolSignal) {
      const t0 = Date.now();
      try {
        const result = await callBackend(path, input, toolSignal);
        recordToolCall(name, t0, true);
        return { content: [{ type: 'text', text: JSON.stringify(result) }], details: result };
      } catch (err) {
        recordToolCall(name, t0, false, err?.message || 'callback_failed');
        throw err;
      }
    },
  }));
  for (const extra of extraTools) {
    tools.push({
      name: extra.name,
      label: extra.name,
      description: extra.description,
      parameters: extra.parameters,
      async execute(_id, input, toolSignal) {
        const t0 = Date.now();
        try {
          const result = await callBackend(`strategy-tools/${extra.name}`, input, toolSignal);
          recordToolCall(extra.name, t0, true);
          return { content: [{ type: 'text', text: JSON.stringify(result) }], details: result };
        } catch (err) {
          recordToolCall(extra.name, t0, false, err?.message || 'tool_failed');
          throw err;
        }
      },
    });
  }
  tools.push({
    name: 'submit_strategy_plan', label: 'Submit strategy plan',
    description: 'Validate one strategic plan. Returns actionable validation errors or terminates with the accepted plan.',
    parameters: submission,
    executionMode: 'sequential',
    async execute(_id, input, toolSignal) {
      if (approvedPlan) throw new Error('Plan already approved');
      const t0 = Date.now();
      const result = await callBackend('submit-strategy-plan', input, toolSignal);
      if (result?.passed !== true || result.terminate !== true || !isObject(result.plan)) {
        const error = typeof result?.error === 'string' ? result.error.slice(0, 500) : 'Python declined the plan';
        recordToolCall('submit_strategy_plan', t0, false, error);
        throw new Error(error);
      }
      recordToolCall('submit_strategy_plan', t0, true);
      approvedPlan = result.plan;
      return { content: [{ type: 'text', text: 'Plan approved' }], details: result.plan, terminate: true };
    },
  });

  const resolvedSystemPrompt = typeof systemPromptAppendix === 'string' && systemPromptAppendix.trim()
    ? `${systemPrompt}\n\n${systemPromptAppendix.trim()}`
    : systemPrompt;

  const agent = new Agent({
    initialState: { model: gateway.model(STRATEGIC_MODEL), systemPrompt: resolvedSystemPrompt, thinkingLevel: 'max', tools },
    toolExecution: 'parallel',
    identity: { attribution: null },
    streamFn: (model, context, options) => {
      const parentSignal = options?.signal ? AbortSignal.any([signal, options.signal]) : signal;
      const turnWatchdog = createIdleWatchdog(idleTimeoutMs, parentSignal);
      const upstreamOnEvent = options?.onProviderStreamEvent;
      const stream = gateway.stream(model, context, {
        ...options,
        signal: turnWatchdog.signal,
        onProviderStreamEvent: frame => {
          upstreamOnEvent?.(frame);
          if (hasProviderEventActivity(frame)) {
            if (firstContentAt === null) firstContentAt = Date.now();
            turnWatchdog.touch();
          }
        },
      });
      stream.result().then(
        () => { if (turnWatchdog.timedOut) timedOut = true; },
        () => { if (turnWatchdog.timedOut) timedOut = true; },
      ).finally(() => turnWatchdog.stop());
      return stream;
    },
    finishTurn({ message }) {
      turns += 1;
      stopReason = message?.stopReason;
      if (Array.isArray(message?.content)) {
        for (const block of message.content) {
          if (block?.type === 'thinking' && typeof block.thinking === 'string' && block.thinking.trim()) {
            reasoningParts.push(block.thinking.trim());
          } else if (block?.type === 'text' && typeof block.text === 'string' && block.text.trim()) {
            reasoningParts.push(block.text.trim());
          }
        }
      } else if (typeof message?.reasoning === 'string' && message.reasoning.trim()) {
        reasoningParts.push(message.reasoning.trim());
      }
      const u = message?.usage;
      if (isObject(u)) {
        const inp = Number(u.input ?? u.inputTokens ?? u.input_tokens ?? 0) || 0;
        const out = Number(u.output ?? u.outputTokens ?? u.output_tokens ?? 0) || 0;
        const cr = Number(u.cacheRead ?? u.cacheReadTokens ?? u.cache_read_input_tokens ?? 0) || 0;
        const tot = Number(u.totalTokens ?? u.total_tokens ?? (inp + out)) || 0;
        usageTotals.inputTokens += inp;
        usageTotals.outputTokens += out;
        usageTotals.cacheReadTokens += cr;
        usageTotals.totalTokens += tot;
      }
      if (timedOut || stopReason === 'aborted' || stopReason === 'error') {
        return { action: 'end' };
      }
      return { action: approvedPlan || turns >= maxTurns ? 'end' : 'continue' };
    },
  });

  const abort = () => agent.abort();
  signal.throwIfAborted();
  signal.addEventListener('abort', abort, { once: true });
  try {
    await agent.prompt(prompt);
    signal.throwIfAborted();
    const durationMs = Date.now() - startedAt;
    return {
      plan: approvedPlan,
      stopReason: timedOut ? 'aborted' : stopReason,
      timedOut,
      turns,
      trace: {
        turns,
        reasoning: reasoningParts.join('\n\n').slice(0, 16000),
        toolCalls,
      },
      usage: usageTotals,
      timing: {
        firstContentMs: firstContentAt !== null ? firstContentAt - startedAt : null,
        durationMs,
      },
    };
  } finally {
    signal.removeEventListener('abort', abort);
  }
}
