import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { DualLayerCockpitPanel } from '../components/dual-layer-cockpit'
import type { AgentAccountCockpitResponse } from '../lib/api'

const mockCockpit: AgentAccountCockpitResponse = {
  status: 'OK',
  generated_at: '2026-12-13T00:00:00Z',
  architecture_mode: 'dual_layer',
  account_id: '81124211',
  symbols: ['GOLDM#', 'EURUSDM#', 'US100CASH#'],
  selected_symbol: 'GOLDM#',
  symbol_profile: {
    symbol: 'GOLD',
    name: '黄金 (Gold)',
    asset_class: 'metal',
    price_precision: 2
  },
  symbol_tabs: [
    {
      symbol: 'GOLDM#',
      name: '黄金 (Gold)',
      price_precision: 2,
      bid: 3749.7,
      ask: 3750.0,
      bias: 'buy',
      confidence: 86,
      gate_trigger_price: 3754.0,
      gate_triggered: false,
      orders_placed: 0
    },
    {
      symbol: 'EURUSDM#',
      name: '欧元/美元',
      price_precision: 5,
      bid: 1.08521,
      ask: 1.08533,
      bias: 'sell',
      confidence: 78,
      gate_trigger_price: null,
      gate_triggered: false,
      orders_placed: 1
    }
  ],
  tick: {
    bid: 3749.7,
    ask: 3750.0,
    spread: 30,
    spread_points: 30,
    spread_price: 0.3,
    spread_unit: 'points',
    spread_atr_pct: 1.44
  },
  active_plan: {
    plan_id: 'plan_81124211_GOLDM#_H1_1797030000',
    timeframe: 'H1',
    bias: 'buy',
    confidence: 86,
    entry_zone_low: 3746.0,
    entry_zone_high: 3752.0,
    allowed_order_types: ['MARKET', 'BUY_LIMIT'],
    stop_loss: 3685.0,
    take_profit_1: 3791.0,
    take_profit_2: 3832.0,
    invalidation_price: 3686.0,
    sl_basis: 'H1_STEP_UP_PREMISE @ 3686.00',
    tp_basis: 'H1_STEP_UP_Z2 @ 3791.00 / H1_STEP_UP_Z3 @ 3832.00',
    orders_placed: 0,
    max_orders: 1,
    active_tickets: [],
    created_at: '2026-12-12T23:00:05Z',
    expires_at: 1797289200,
    expires_at_utc: '2026-12-15T23:00:00Z',
    summary: '守住 3686 前提，摸到 3754 解锁回踩做多看 3791/3832',
    conditions: 'M15 出现看涨吞没或 PinBar 收线确认入场',
    gate_trigger_price: 3754.0,
    gate_trigger_mode: 'touch',
    gate_triggered: false,
    skills_used: ['step-ladder', 'smc']
  },
  recent_plans: [],
  traces: [
    {
      run_id: 'run_81124211_GOLDM__H1_1797030000',
      account_id: '81124211',
      symbol: 'GOLDM#',
      timeframe: 'H1',
      bar_time: 1797030000,
      status: 'ok',
      plan_id: 'plan_81124211_GOLDM#_H1_1797030000',
      reasoning: 'D1 已收盘基准 Pivot 稳定在 3700.76，H1 阶梯筹码在 3748 形成高量节点支撑。',
      tool_calls: [
        { tool: 'get_market_structure', durationMs: 12, ok: true },
        { tool: 'scan_step_ladder', durationMs: 28, ok: true }
      ],
      skills_used: ['step-ladder', 'smc'],
      usage: { inputTokens: 4200, outputTokens: 980, totalTokens: 5180 },
      duration_ms: 6400,
      error_text: '',
      created_at: '2026-12-12T23:00:05Z'
    }
  ],
  patrol_logs: [
    {
      id: 'pl_1',
      account_id: '81124211',
      symbol: 'GOLDM#',
      action_taken: 'awaiting_gate_trigger',
      summary: '尚未触达前置闯关门禁 3754.00，0 token 等待闯关确认',
      created_at: '2026-12-12T23:15:02Z'
    },
    {
      id: 'pl_2',
      account_id: '81124211',
      symbol: 'GOLDM#',
      action_taken: 'AUTO_BREAKEVEN',
      summary: '持仓 #1002 (BUY) 自动推保本 SL 3685.00 -> 3748.02 (split_leg_a_tp1_closed)',
      created_at: '2026-12-12T22:45:02Z'
    }
  ],
  memory: {
    outcome_logs: [
      {
        id: 11,
        plan_id: 'plan_prev_1',
        event_type: 'trade_closed',
        summary: '已平仓 #1001 [TP1] BUY 3710.00->3748.00 盈亏=+228.00 R=+1.42R 持仓=95min skills=[step-ladder]',
        created_at: '2026-12-12T22:44:50Z'
      }
    ],
    review_logs: [],
    calibration: {
      sample_size: 8,
      wins: 6,
      losses: 2,
      win_rate_pct: 75.0,
      total_profit: 642.5,
      expectancy: 80.31,
      streak: 3,
      by_skill: {
        'step-ladder': { trades: 5, wins: 4, profit: 480.0, win_rate_pct: 80.0 }
      },
      prompt_line: '近8笔AI战绩: 胜率=75.0%'
    }
  },
  macro_window: {
    blackout_active: false,
    severity: 'NONE',
    active_events: [],
    upcoming_events: [],
    guidance: '未来 24 小时无迫近黑窗阻断。'
  },
  cross_asset: {
    account_exposure: {
      total_open_market_positions: 1,
      total_lots: 0.04,
      total_floating_profit: 48.2
    },
    peers: [
      { symbol: 'SILVERM#', price: 31.425, change_24h_pct: 1.15, h1_rsi: 61.2, active_plan_bias: 'buy' }
    ],
    confluence_notes: ['贵金属同向共振：黄金 24H +0.85% / 白银 24H +1.15%。']
  }
}

describe('DualLayerCockpitPanel', () => {
  afterEach(() => {
    cleanup()
  })

  it('renders multi-symbol tabs, dual-unit spread, price ruler, reasoning trace, and skill calibration', () => {
    const onSelectSymbol = vi.fn()
    render(
      <DualLayerCockpitPanel
        accountId="81124211"
        cockpit={mockCockpit}
        onSelectSymbol={onSelectSymbol}
        onRefresh={() => {}}
      />
    )

    expect(screen.getByText('双层智能交易中枢')).toBeInTheDocument()
    expect(screen.getByText('GOLDM#')).toBeInTheDocument()
    expect(screen.getByText('EURUSDM#')).toBeInTheDocument()
    expect(screen.getByText(/点差 30 微点（价格差 0.3 · 占 H1 ATR 1.44%）/)).toBeInTheDocument()
    expect(screen.getByText(/守住 3686 前提，摸到 3754 解锁回踩做多/)).toBeInTheDocument()
    expect(screen.getByText(/step-ladder: 4\/5 \(80%\)/)).toBeInTheDocument()
    expect(screen.getByText(/D1 已收盘基准 Pivot 稳定在 3700.76/)).toBeInTheDocument()
    expect(screen.getByText('AUTO_BREAKEVEN')).toBeInTheDocument()

    fireEvent.click(screen.getByText('EURUSDM#'))
    expect(onSelectSymbol).toHaveBeenCalledWith('EURUSDM#')
  })
})
