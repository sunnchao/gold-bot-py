export type Tone = 'green' | 'amber' | 'blue' | 'orange' | 'red' | 'neutral'

export type OverviewCard = {
  title: string
  value: string
  detail: string
  tone: Tone | string
}

export type OverviewAccount = {
  account_id: string
  broker: string
  server_name: string
  connected: boolean
  balance: number
  equity: number
  positions: number
  market_open: boolean
  is_trade_allowed: boolean
}

export type OverviewResponse = {
  status: string
  generated_at: string
  cards: OverviewCard[]
  accounts: OverviewAccount[]
}

export type AccountsResponse = {
  status: string
  accounts: OverviewAccount[]
}

export type DecisionEvent = {
  id: number
  decision_id: string
  account_id: string
  symbol: string
  stage: string
  status: string
  reason_codes: string[]
  summary: Record<string, unknown>
  related_command_id: string
  created_at: string
}

export type AccountDetail = {
  status: string
  account: {
    account_id: string
    equity: number
    balance: number
    margin: number
    free_margin: number
    currency: string
    leverage: number
    broker: string
    server_name: string
    connected: boolean
  }
  market: {
    symbol: string
    bid: number
    ask: number
    spread: number
    time: string
  }
  positions: Array<{
    ticket: number
    strategy: string
    magic?: number
    direction: string
    entry_price: number
    current_price: number
    lots: number
    profit: number
    pnl_percent: number
    sl: number
    tp: number
    hold_seconds?: number
    hold_hours: number
    comment: string
  }>
  indicators: Record<
    string,
    | {
        close: number
        open?: number
        high?: number
        low?: number
        ema20: number
        ema50: number
        ema200?: number
        rsi: number
        adx: number
        atr: number
        macd?: number
        macd_signal?: number
        macd_hist: number
        bb_upper: number
        bb_middle: number
        bb_lower: number
        stoch_k: number
        stoch_d?: number
        vol_sma?: number
        fib_236?: number
        fib_382?: number
        fib_500?: number
        fib_618?: number
        fib_786?: number
        pp?: number
        r1?: number
        r2?: number
        s1?: number
        s2?: number
        bars_count: number
      }
    | null
  >
  ai_result: Record<string, unknown>
  market_filters?: unknown
  decision_events?: DecisionEvent[]
}

export type CutoverReport = {
  ready: boolean
  protocol_error_rate: number
  signal_drift_rate: number
  command_drift_rate: number
  last_shadow_event_at: string
  missing_capabilities: string[]
}

export type AuditSummaryItem = {
  label: string
  value: string
  detail: string
  tone: Tone | string
}

export type DashboardEvent = {
  event_id: string
  event_type: string
  account_id?: string
  source: string
  timestamp: string
  payload: Record<string, unknown> | null
}

export type AuditResponse = {
  status: string
  generated_at: string
  report: CutoverReport
  summary: AuditSummaryItem[]
  events: DashboardEvent[]
}

export type AgentPlanSummary = {
  plan_id: string
  timeframe: string
  bias: 'buy' | 'sell' | 'hold' | string
  confidence: number
  entry_zone_low: number
  entry_zone_high: number
  allowed_order_types: string[]
  stop_loss: number | null
  take_profit_1: number | null
  take_profit_2: number | null
  invalidation_price: number | null
  sl_basis: string
  tp_basis: string
  orders_placed: number
  max_orders: number
  active_tickets: number[]
  created_at: string
  expires_at: number
  expires_at_utc: string
  summary: string
  conditions: string
  gate_trigger_price?: number
  gate_trigger_mode?: string
  gate_triggered?: boolean
  status?: string
  skills_used?: string[]
}

export type AgentRunTrace = {
  run_id: string
  account_id: string
  symbol: string
  timeframe: string
  bar_time: number
  status: string
  plan_id: string | null
  reasoning: string
  tool_calls: Array<{ tool?: string; name?: string; durationMs?: number; ok?: boolean; error?: string }>
  skills_used: string[]
  usage: { inputTokens?: number; outputTokens?: number; cacheReadTokens?: number; totalTokens?: number }
  duration_ms: number
  error_text: string
  created_at: string
}

export type AgentPatrolLog = {
  id: string
  account_id: string
  symbol: string
  action_taken: string
  summary: string
  created_at: string
  details?: Record<string, unknown>
}

export type AgentMacroWindow = {
  blackout_active: boolean
  severity: 'NONE' | 'HIGH' | 'CRITICAL' | string
  active_events: Array<{ event_id: string; title: string; currency: string; minutes_remaining?: number }>
  upcoming_events: Array<{ event_id: string; title: string; currency: string; minutes_until_start?: number }>
  guidance: string
}

export type AgentOverviewResponse = {
  status: string
  generated_at: string
  architecture_mode: string
  summary: {
    active_directional_plans: number
    active_hold_plans: number
    ai_closed_trades: number
    ai_win_rate_pct: number
    ai_net_profit: number
    tokens_24h: number
    patrol_action_counts: Record<string, number>
  }
  macro_window: AgentMacroWindow
  custom_blackouts: Array<{
    event_id: string
    title: string
    currency: string
    severity: string
    starts_at: number
    ends_at: number
  }>
  accounts: Array<{
    account_id: string
    symbols: string[]
    symbol_plans: Array<{ symbol: string; bias: string; plan_id: string | null; confidence?: number }>
  }>
}

export type AgentAccountCockpitResponse = {
  status: string
  generated_at: string
  architecture_mode: string
  account_id: string
  symbols: string[]
  selected_symbol: string
  symbol_profile: {
    symbol: string
    name: string
    asset_class: string
    price_precision: number
  }
  symbol_tabs: Array<{
    symbol: string
    name: string
    price_precision: number
    bid: number
    ask: number
    bias: string
    confidence: number
    gate_trigger_price?: number | null
    gate_triggered?: boolean
    orders_placed: number
  }>
  tick: {
    bid: number
    ask: number
    spread: number
    spread_points: number
    spread_price: number
    spread_unit: string
    spread_atr_pct: number | null
  }
  active_plan: AgentPlanSummary | null
  recent_plans: AgentPlanSummary[]
  traces: AgentRunTrace[]
  patrol_logs: AgentPatrolLog[]
  memory: {
    outcome_logs: Array<{ id: number; plan_id: string | null; event_type: string; summary: string; created_at: string }>
    review_logs: Array<{ id: number; plan_id: string | null; event_type: string; summary: string; created_at: string }>
    calibration: {
      sample_size: number
      wins?: number
      losses?: number
      win_rate_pct: number
      total_profit: number
      expectancy: number
      streak: number
      by_skill: Record<string, { trades: number; wins: number; profit: number; win_rate_pct: number }>
      prompt_line: string
    }
  }
  macro_window: AgentMacroWindow
  cross_asset: {
    account_exposure: {
      total_open_market_positions: number
      total_lots: number
      total_floating_profit: number
    }
    peers: Array<{
      symbol: string
      price: number
      change_24h_pct: number
      h1_rsi: number | null
      active_plan_bias: string | null
    }>
    confluence_notes: string[]
  }
}

const tokenStorageKey = 'gold-bot.dashboard-token'

export function resolveDashboardToken(): string {
  if (typeof window === 'undefined') {
    return ''
  }

  const storage = window.localStorage
  const url = new URL(window.location.href)
  const fromQuery = url.searchParams.get('token')?.trim() ?? ''
  if (fromQuery) {
    if (storage && typeof storage.setItem === 'function') {
      storage.setItem(tokenStorageKey, fromQuery)
    }
    return fromQuery
  }

  if (storage && typeof storage.getItem === 'function') {
    return storage.getItem(tokenStorageKey)?.trim() ?? ''
  }
  return ''
}

export function buildRealtimeURL(token: string): string {
  if (typeof window === 'undefined') {
    return ''
  }
  const url = new URL('/api/v1/ws/events', window.location.origin)
  url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:'
  if (token) {
    url.searchParams.set('token', token)
  }
  return url.toString()
}

async function requestJSON<T>(path: string): Promise<T> {
  const token = resolveDashboardToken()
  const response = await fetch(path, {
    cache: 'no-store',
    headers: token ? { 'X-API-Token': token } : {}
  })

  if (!response.ok) {
    let message = `${response.status} ${response.statusText}`
    try {
      const body = (await response.json()) as { message?: string }
      if (body.message) {
        message = body.message
      }
    } catch {}

    if (!token && (response.status === 401 || response.status === 403)) {
      message = '访问被拒绝，请使用 ?token=... 参数打开面板。'
    }
    throw new Error(message)
  }

  return (await response.json()) as T
}

export function getOverview() {
  return requestJSON<OverviewResponse>('/api/v1/overview')
}

export function getAccounts() {
  return requestJSON<AccountsResponse>('/api/v1/accounts')
}

export function getAccountDetail(accountId: string) {
  return requestJSON<AccountDetail>(`/api/v1/accounts/${encodeURIComponent(accountId)}`)
}

export function getAudit() {
  return requestJSON<AuditResponse>('/api/v1/audit')
}

export function getAgentOverview() {
  return requestJSON<AgentOverviewResponse>('/api/v1/agent/overview')
}

export function getAgentAccountCockpit(accountId: string, symbol?: string) {
  const qs = symbol ? `?symbol=${encodeURIComponent(symbol)}` : ''
  return requestJSON<AgentAccountCockpitResponse>(
    `/api/v1/agent/accounts/${encodeURIComponent(accountId)}${qs}`
  )
}

export async function postAgentAccountAction(
  accountId: string,
  payload: Record<string, unknown>
): Promise<Record<string, unknown>> {
  const token = resolveDashboardToken()
  const response = await fetch(`/api/v1/agent/accounts/${encodeURIComponent(accountId)}/actions`, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      ...(token ? { 'X-API-Token': token } : {})
    },
    body: JSON.stringify(payload)
  })
  const body = (await response.json().catch(() => ({}))) as Record<string, unknown>
  if (!response.ok) {
    const msg = typeof body.message === 'string' ? body.message : `${response.status} ${response.statusText}`
    throw new Error(msg)
  }
  return body
}
