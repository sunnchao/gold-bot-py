import { useState } from 'react'
import {
  postAgentAccountAction,
  type AgentAccountCockpitResponse,
  type AgentPlanSummary
} from '../lib/api'
import { EmptyState, Panel, ToneBadge } from './ui'
import { formatTimestamp } from '../lib/format'

function fmtPrice(val: number | null | undefined, precision: number): string {
  if (val == null || !Number.isFinite(val) || val <= 0) {
    return '—'
  }
  return val.toFixed(Math.max(0, Math.min(6, precision)))
}

function biasTone(bias: string): 'green' | 'red' | 'amber' | 'neutral' {
  const b = bias.toLowerCase()
  if (b === 'buy') return 'green'
  if (b === 'sell') return 'red'
  if (b === 'hold') return 'amber'
  return 'neutral'
}

function biasLabel(bias: string): string {
  const b = bias.toLowerCase()
  if (b === 'buy') return '做多剧本'
  if (b === 'sell') return '做空剧本'
  if (b === 'hold') return '观望待机'
  return '无剧本'
}

export function DualLayerCockpitPanel({
  accountId,
  cockpit,
  onSelectSymbol,
  onRefresh
}: {
  accountId: string
  cockpit: AgentAccountCockpitResponse
  onSelectSymbol: (symbol: string) => void
  onRefresh: () => void
}) {
  const [busyAction, setBusyAction] = useState('')
  const [feedback, setFeedback] = useState('')
  const [expandedTraceId, setExpandedTraceId] = useState<string | null>(
    cockpit.traces[0]?.run_id ?? null
  )

  const precision = cockpit.symbol_profile.price_precision ?? 2
  const plan = cockpit.active_plan
  const midPrice =
    cockpit.tick.bid > 0 && cockpit.tick.ask > 0
      ? (cockpit.tick.bid + cockpit.tick.ask) / 2
      : cockpit.tick.bid || cockpit.tick.ask
  const cal = cockpit.memory.calibration

  async function runOperatorAction(actionName: string, payload: Record<string, unknown>, doneMsg: string) {
    setBusyAction(actionName)
    setFeedback('')
    try {
      await postAgentAccountAction(accountId, payload)
      setFeedback(doneMsg)
      onRefresh()
    } catch (err: unknown) {
      setFeedback(err instanceof Error ? `操作失败：${err.message}` : '操作执行失败')
    } finally {
      setBusyAction('')
    }
  }

  return (
    <div className="space-y-6" data-testid="dual-layer-cockpit">
      {/* 多品种切换导航条 + 宏观事件黑窗状态 */}
      <Panel
        title="双层智能交易中枢"
        subtitle={`${cockpit.symbol_profile.name} · 战略推理 + 巡检门禁 + 在途保本联动`}
      >
        <div className="flex flex-wrap items-center justify-between gap-3 border-b border-white/10 pb-4">
          <div className="flex flex-wrap gap-2" role="tablist" aria-label="交易品种切换">
            {cockpit.symbol_tabs.map((tab) => {
              const isSelected = tab.symbol === cockpit.selected_symbol
              return (
                <button
                  key={tab.symbol}
                  type="button"
                  role="tab"
                  aria-selected={isSelected}
                  onClick={() => onSelectSymbol(tab.symbol)}
                  className={`flex items-center gap-2 rounded-xl border px-3.5 py-2 text-sm transition ${
                    isSelected
                      ? 'border-amber-300/50 bg-amber-300/15 font-semibold text-stone-50'
                      : 'border-white/10 bg-black/25 text-stone-300 hover:border-white/25 hover:text-stone-100'
                  }`}
                >
                  <span>{tab.symbol}</span>
                  <ToneBadge tone={biasTone(tab.bias)}>{biasLabel(tab.bias)}</ToneBadge>
                  {tab.gate_trigger_price ? (
                    <span className="text-xs text-amber-200/90">
                      {tab.gate_triggered ? '门禁已解锁' : '待闯关'}
                    </span>
                  ) : null}
                </button>
              )
            })}
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              disabled={busyAction !== ''}
              onClick={() =>
                void runOperatorAction(
                  'review',
                  { action: 'trigger_strategic_review', symbol: cockpit.selected_symbol },
                  `已完成 ${cockpit.selected_symbol} 战略重评`
                )
              }
              className="rounded-xl border border-emerald-400/35 bg-emerald-500/15 px-3.5 py-1.5 text-xs font-medium text-emerald-100 hover:bg-emerald-500/25 disabled:opacity-50"
            >
              {busyAction === 'review' ? '重评执行中...' : '立即重评当前品种'}
            </button>
            {plan && plan.bias !== 'hold' ? (
              <button
                type="button"
                disabled={busyAction !== ''}
                onClick={() =>
                  void runOperatorAction(
                    'invalidate',
                    { action: 'invalidate_active_plan', symbol: cockpit.selected_symbol },
                    `已作废 ${cockpit.selected_symbol} 当前剧本并清理挂单`
                  )
                }
                className="rounded-xl border border-rose-400/35 bg-rose-500/15 px-3.5 py-1.5 text-xs font-medium text-rose-100 hover:bg-rose-500/25 disabled:opacity-50"
              >
                {busyAction === 'invalidate' ? '作废中...' : '作废当前剧本'}
              </button>
            ) : null}
            <button
              type="button"
              disabled={busyAction !== ''}
              onClick={() =>
                void runOperatorAction(
                  'blackout',
                  {
                    action: 'add_macro_blackout',
                    title: '人工临时高危数据黑窗',
                    currency: 'USD',
                    duration_minutes: 60
                  },
                  '已开启 60 分钟高危事件禁开新仓黑窗'
                )
              }
              className="rounded-xl border border-amber-400/35 bg-amber-500/15 px-3.5 py-1.5 text-xs font-medium text-amber-100 hover:bg-amber-500/25 disabled:opacity-50"
            >
              新增 60 分钟禁开仓黑窗
            </button>
          </div>
        </div>

        {feedback ? (
          <p className="mt-3 rounded-xl border border-sky-400/25 bg-sky-500/10 px-3.5 py-2 text-xs text-sky-100">
            {feedback}
          </p>
        ) : null}

        {/* 实时双单位点差 + 宏观事件窗口 + 跨品种共振 */}
        <div className="mt-4 grid gap-3 md:grid-cols-3">
          <div className="rounded-2xl bg-black/25 px-4 py-3">
            <p className="text-xs text-stone-400">实时盘口与真实价格点差</p>
            <p className="mt-1 font-mono text-base font-semibold text-stone-100">
              {fmtPrice(cockpit.tick.bid, precision)} / {fmtPrice(cockpit.tick.ask, precision)}
            </p>
            <p className="mt-1 text-xs text-stone-400">
              点差 {cockpit.tick.spread_points} 微点（价格差 {cockpit.tick.spread_price}
              {cockpit.tick.spread_atr_pct != null ? ` · 占 H1 ATR ${cockpit.tick.spread_atr_pct}%` : ''}）
            </p>
          </div>

          <div className="rounded-2xl bg-black/25 px-4 py-3">
            <div className="flex items-center justify-between gap-2">
              <p className="text-xs text-stone-400">宏观数据黑窗监控</p>
              <ToneBadge
                tone={
                  cockpit.macro_window.blackout_active
                    ? 'red'
                    : cockpit.macro_window.severity === 'HIGH'
                      ? 'amber'
                      : 'green'
                }
              >
                {cockpit.macro_window.blackout_active ? '禁开新仓黑窗中' : '正常交易窗口'}
              </ToneBadge>
            </div>
            <p className="mt-1.5 text-xs leading-5 text-stone-200">{cockpit.macro_window.guidance}</p>
          </div>

          <div className="rounded-2xl bg-black/25 px-4 py-3">
            <p className="text-xs text-stone-400">跨品种共振与账户总敞口</p>
            <p className="mt-1 text-xs font-medium text-stone-100">
              全账户在途 {cockpit.cross_asset.account_exposure.total_open_market_positions} 笔 · 共{' '}
              {cockpit.cross_asset.account_exposure.total_lots} 手
            </p>
            <p className="mt-1 text-xs text-stone-400">
              {cockpit.cross_asset.confluence_notes[0] ??
                (cockpit.cross_asset.peers.length > 0
                  ? `联动监控：${cockpit.cross_asset.peers
                      .slice(0, 3)
                      .map((p) => `${p.symbol} (${p.change_24h_pct >= 0 ? '+' : ''}${p.change_24h_pct}%)`)
                      .join(' · ')}`
                  : '暂无兄弟品种对比快照')}
            </p>
          </div>
        </div>
      </Panel>

      {/* 当前单活战略剧本 + 空间价格阶梯尺 */}
      <div className="grid gap-6 xl:grid-cols-[1.15fr_0.85fr]">
        <Panel
          title={`当前生效战略剧本（${cockpit.selected_symbol}）`}
          subtitle={
            plan
              ? `${plan.plan_id} · 周期 ${plan.timeframe} · 配额 ${plan.orders_placed}/${plan.max_orders}`
              : '等待下一根战略周期收线或手动触发重评'
          }
        >
          {plan ? (
            <div className="space-y-4">
              <div className="flex flex-wrap items-center gap-2">
                <ToneBadge tone={biasTone(plan.bias)}>{biasLabel(plan.bias)}</ToneBadge>
                <ToneBadge tone="blue">置信度 {plan.confidence}%</ToneBadge>
                {plan.gate_trigger_price ? (
                  <ToneBadge tone={plan.gate_triggered ? 'green' : 'amber'}>
                    闯关门禁 {fmtPrice(plan.gate_trigger_price, precision)} (
                    {plan.gate_triggered ? '已触达解锁' : `待 ${plan.gate_trigger_mode ?? 'touch'}`})
                  </ToneBadge>
                ) : null}
                {plan.expires_at_utc ? (
                  <span className="text-xs text-stone-400">有效至 {formatTimestamp(plan.expires_at_utc)}</span>
                ) : null}
              </div>

              {plan.bias === 'buy' || plan.bias === 'sell' ? (
                <PriceStructureRuler plan={plan} currentPrice={midPrice} precision={precision} />
              ) : null}

              <p className="rounded-2xl bg-black/25 px-4 py-3 text-sm leading-6 text-stone-100">
                {plan.summary || '战略层未附摘要'}
              </p>

              {plan.conditions ? (
                <div className="rounded-2xl border border-amber-300/20 bg-amber-400/5 px-4 py-3 text-xs leading-5 text-amber-100">
                  <span className="font-semibold">巡检执行条件：</span>
                  {plan.conditions}
                </div>
              ) : null}

              <div className="grid gap-3 text-xs sm:grid-cols-2">
                <div className="rounded-xl bg-black/20 px-3.5 py-2.5">
                  <span className="text-stone-400">止损结构依据：</span>
                  <p className="mt-1 font-mono text-stone-200">{plan.sl_basis || '—'}</p>
                </div>
                <div className="rounded-xl bg-black/20 px-3.5 py-2.5">
                  <span className="text-stone-400">止盈结构依据（60% TP1 / 40% TP2）：</span>
                  <p className="mt-1 font-mono text-stone-200">{plan.tp_basis || '—'}</p>
                </div>
              </div>
            </div>
          ) : (
            <EmptyState
              title="当前品种暂无活跃剧本"
              detail="可点击右上角「立即重评当前品种」手动唤醒战略 Agent 分析最新收盘结构。"
            />
          )}
        </Panel>

        {/* 双轨因果记忆与 Skill 自进化统计 */}
        <Panel
          title="因果记忆与战绩自校准"
          subtitle="交易结果池与每小时例行复盘物理隔离，防止盈亏教训被冲刷。"
        >
          <div className="space-y-4">
            <div className="rounded-2xl bg-black/25 px-4 py-3">
              <div className="flex items-center justify-between gap-2">
                <p className="text-xs text-stone-400">近期 AI 信号闭环绩效</p>
                <ToneBadge tone={cal.win_rate_pct >= 50 ? 'green' : cal.sample_size > 0 ? 'amber' : 'neutral'}>
                  {cal.sample_size > 0 ? `样本 ${cal.sample_size} 笔 · 胜率 ${cal.win_rate_pct}%` : '暂无平仓样本'}
                </ToneBadge>
              </div>
              {cal.sample_size > 0 ? (
                <div className="mt-2 space-y-1.5 text-xs text-stone-200">
                  <p>
                    累计净利 <span className="font-mono font-semibold">{cal.total_profit >= 0 ? '+' : ''}{cal.total_profit}</span> ·
                    单笔期望 <span className="font-mono">{cal.expectancy >= 0 ? '+' : ''}{cal.expectancy}</span>
                  </p>
                  {Object.keys(cal.by_skill).length > 0 ? (
                    <div className="flex flex-wrap gap-1.5 pt-1">
                      {Object.entries(cal.by_skill).map(([skill, st]) => (
                        <span
                          key={skill}
                          className="rounded-lg border border-sky-400/25 bg-sky-500/10 px-2 py-0.5 font-mono text-[11px] text-sky-100"
                        >
                          {skill}: {st.wins}/{st.trades} ({st.win_rate_pct}%)
                        </span>
                      ))}
                    </div>
                  ) : null}
                </div>
              ) : (
                <p className="mt-1.5 text-xs text-stone-400">
                  待 AI 拆单成交平仓后，系统自动按 plan_id 回链统计各 Skill 胜率与达成 R 倍数。
                </p>
              )}
            </div>

            <div className="space-y-2">
              <p className="text-xs font-medium text-stone-300">交易与失效因果记忆（独立池）</p>
              {cockpit.memory.outcome_logs.length > 0 ? (
                <div className="max-h-52 space-y-2 overflow-y-auto pr-1">
                  {cockpit.memory.outcome_logs.slice(0, 5).map((item) => (
                    <div key={item.id} className="rounded-xl bg-black/20 px-3 py-2 text-xs">
                      <div className="flex items-center justify-between text-stone-400">
                        <span className="font-mono text-amber-200/90">{item.event_type}</span>
                        <span>{formatTimestamp(item.created_at)}</span>
                      </div>
                      <p className="mt-1 text-stone-200">{item.summary}</p>
                    </div>
                  ))}
                </div>
              ) : (
                <p className="rounded-xl bg-black/20 px-3 py-2.5 text-xs text-stone-400">
                  当前品种暂无平仓或失效事件记录。
                </p>
              )}
            </div>
          </div>
        </Panel>
      </div>

      {/* 战略推理思维链 Trace + 巡检战术门禁日志流 */}
      <div className="grid gap-6 xl:grid-cols-2">
        <Panel title="战略层思维链与工具轨迹" subtitle="qwen4-max 完整推理摘要、已加载 Skills 与 Token 消耗。">
          {cockpit.traces.length > 0 ? (
            <div className="space-y-3">
              {cockpit.traces.slice(0, 5).map((tr) => {
                const isOpen = expandedTraceId === tr.run_id
                return (
                  <article key={tr.run_id} className="rounded-2xl border border-white/10 bg-black/20 px-4 py-3">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="flex items-center gap-2">
                        <ToneBadge tone={tr.status === 'error' ? 'red' : tr.status === 'keep' ? 'blue' : 'green'}>
                          {tr.status}
                        </ToneBadge>
                        <span className="font-mono text-xs text-stone-300">{tr.timeframe}</span>
                        <span className="text-xs text-stone-400">{formatTimestamp(tr.created_at)}</span>
                      </div>
                      <button
                        type="button"
                        onClick={() => setExpandedTraceId(isOpen ? null : tr.run_id)}
                        className="text-xs text-amber-200 hover:underline"
                      >
                        {isOpen ? '收起推理' : '展开推理'}
                      </button>
                    </div>

                    <div className="mt-2 flex flex-wrap gap-1.5 text-[11px] text-stone-400">
                      <span>耗时 {(tr.duration_ms / 1000).toFixed(1)}s</span>
                      {tr.usage?.totalTokens ? <span>· {tr.usage.totalTokens} tokens</span> : null}
                      {tr.skills_used.map((sk) => (
                        <span key={sk} className="rounded bg-sky-500/15 px-1.5 py-0.5 font-mono text-sky-200">
                          {sk}
                        </span>
                      ))}
                    </div>

                    {isOpen ? (
                      <div className="mt-3 space-y-2 border-t border-white/10 pt-3 text-xs">
                        {tr.error_text ? (
                          <p className="rounded-lg bg-rose-500/15 px-3 py-2 text-rose-200">{tr.error_text}</p>
                        ) : null}
                        {tr.tool_calls.length > 0 ? (
                          <div className="flex flex-wrap gap-1.5">
                            {tr.tool_calls.map((tc, idx) => (
                              <span
                                key={`${tc.tool ?? tc.name ?? idx}-${idx}`}
                                className={`rounded px-2 py-0.5 font-mono text-[11px] ${
                                  tc.ok === false
                                    ? 'bg-rose-500/20 text-rose-200'
                                    : 'bg-white/10 text-stone-200'
                                }`}
                              >
                                {tc.tool ?? tc.name ?? 'tool'}
                                {tc.durationMs != null ? ` (${tc.durationMs}ms)` : ''}
                              </span>
                            ))}
                          </div>
                        ) : null}
                        <pre className="max-h-56 overflow-y-auto whitespace-pre-wrap rounded-xl bg-black/40 p-3 font-mono text-[11px] leading-5 text-stone-300">
                          {tr.reasoning || '本次调用未返回显式思维链文本。'}
                        </pre>
                      </div>
                    ) : null}
                  </article>
                )
              })}
            </div>
          ) : (
            <EmptyState title="暂无战略推理留痕" detail="下一轮战略周期复盘完成后将在此记录完整思维链与工具调用轨迹。" />
          )}
        </Panel>

        <Panel title="巡检层门禁与持仓生命周期流水" subtitle="0-Token 近区过滤、闯关门禁、拆单入场与自动推保本日志。">
          {cockpit.patrol_logs.length > 0 ? (
            <div className="max-h-[420px] space-y-2.5 overflow-y-auto pr-1">
              {cockpit.patrol_logs.slice(0, 12).map((pl) => (
                <div key={pl.id} className="rounded-xl bg-black/20 px-3.5 py-2.5 text-xs">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <ToneBadge
                      tone={
                        pl.action_taken.startsWith('dispatched') || pl.action_taken === 'AUTO_BREAKEVEN'
                          ? 'green'
                          : pl.action_taken.startsWith('blocked')
                            ? 'red'
                            : 'neutral'
                      }
                    >
                      {pl.action_taken}
                    </ToneBadge>
                    <span className="text-stone-400">{formatTimestamp(pl.created_at)}</span>
                  </div>
                  <p className="mt-1.5 leading-5 text-stone-200">{pl.summary}</p>
                </div>
              ))}
            </div>
          ) : (
            <EmptyState title="暂无巡检记录" detail="巡检周期（如 M15）收线或持仓触发保本后将实时展示。" />
          )}
        </Panel>
      </div>
    </div>
  )
}

function PriceStructureRuler({
  plan,
  currentPrice,
  precision
}: {
  plan: AgentPlanSummary
  currentPrice: number
  precision: number
}) {
  const markers = [
    { key: 'SL', label: '止损 SL', price: plan.stop_loss, color: 'text-rose-300 border-rose-400/40 bg-rose-500/15' },
    {
      key: 'INV',
      label: '失效位',
      price: plan.invalidation_price,
      color: 'text-orange-200 border-orange-400/40 bg-orange-500/10'
    },
    {
      key: 'ENTRY',
      label: '入场区间',
      price:
        plan.entry_zone_low > 0 && plan.entry_zone_high > 0
          ? (plan.entry_zone_low + plan.entry_zone_high) / 2
          : null,
      text: `${fmtPrice(plan.entry_zone_low, precision)} – ${fmtPrice(plan.entry_zone_high, precision)}`,
      color: 'text-sky-200 border-sky-400/40 bg-sky-500/15'
    },
    ...(plan.gate_trigger_price
      ? [
          {
            key: 'GATE',
            label: '闯关门禁',
            price: plan.gate_trigger_price,
            color: 'text-amber-200 border-amber-400/40 bg-amber-500/15'
          }
        ]
      : []),
    ...(currentPrice > 0
      ? [
          {
            key: 'NOW',
            label: '当前现价',
            price: currentPrice,
            color: 'text-stone-50 border-white/50 bg-white/15'
          }
        ]
      : []),
    { key: 'TP1', label: 'TP1 (60%推保本)', price: plan.take_profit_1, color: 'text-emerald-200 border-emerald-400/40 bg-emerald-500/15' },
    { key: 'TP2', label: 'TP2 (40%尾仓)', price: plan.take_profit_2, color: 'text-emerald-100 border-emerald-300/50 bg-emerald-500/25' }
  ].filter((m) => m.price != null && Number.isFinite(m.price) && (m.price as number) > 0)

  markers.sort((a, b) => (a.price as number) - (b.price as number))

  return (
    <div className="rounded-2xl border border-white/10 bg-black/30 p-3.5">
      <p className="mb-2.5 text-xs text-stone-400">结构价格阶梯轴（按价格从低到高排列）</p>
      <div className="grid gap-2 sm:grid-cols-3 lg:grid-cols-6">
        {markers.map((m) => (
          <div key={m.key} className={`rounded-xl border px-3 py-2 ${m.color}`}>
            <p className="text-[11px] opacity-85">{m.label}</p>
            <p className="mt-0.5 font-mono text-xs font-semibold">
              {'text' in m && m.text ? m.text : fmtPrice(m.price, precision)}
            </p>
          </div>
        ))}
      </div>
    </div>
  )
}
