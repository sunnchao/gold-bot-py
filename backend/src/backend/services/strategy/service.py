"""战略层主编排服务（Spec §1 / §4.2 / §6）。

职责：
1. 置位 refreshing 写屏障（TTL 600s）并标记上一生效剧本刷新中；
2. 组装结构缓存、候选结构槽位表、≤1500 字 ### STRATEGY_MEMORY、实盘持仓/挂单（拆单归组与保本状态）；
3. 调起 pi-runtime POST /v1/agent/strategic（由 pi-agent-core + qwen4-max 驱动工具循环）；
4. 校验落库：同事务 superseded 旧剧本、Write-Through 更新 Redis、写入战略复盘记忆；
5. 若旧剧本有残留未成交挂单则先全量下发 CANCEL_PENDING 防 duplicate_pending，否则立即异步补跑巡检；
6. 超时/异常时清除写屏障并恢复未过期旧剧本，发飞书告警，不阻塞巡检硬失效撤单。
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from backend.agents.config.symbol_profile import canonicalize_broker_symbol, normalize_tick_spread
from backend.agents.tools.pi_client import PiClient
from backend.persistence.records import EaRecord
from backend.persistence.store import EaStore
from backend.persistence.strategy_support import (
    MAX_PLAN_TRADING_DAYS,
    bar_close_utc,
    broker_clock_offset_seconds,
    compute_plan_max_expires_at,
    normalize_bar_time,
)
from backend.services.strategy.cross_asset import build_cross_asset_context
from backend.services.strategy.htf_cache import (
    HtfStructureRefreshService,
    align_bars_to_close_boundary,
    compute_close_end_ts,
    load_bars_ascending,
)
from backend.services.strategy.macro_events import MacroEventService
from backend.services.strategy.plan_cache import StrategyPlanStateManager
from backend.services.strategy.skills_registry import StrategySkillRegistry
from backend.services.strategy.tool_registry import (
    StrategyToolRegistry,
    create_default_strategy_tool_registry,
)
from backend.services.strategy.validator import validate_strategy_plan
from backend.trading_core.indicators.index import atr as _compute_atr
from backend.trading_core.riskgate.riskgate import (
    evaluate_market_filters,
    max_spread_for_market_filter,
)

__all__ = [
    "RunContext",
    "StrategicReviewService",
    "build_dual_track_memory_prompt",
    "build_market_regime_summary",
    "build_performance_calibration_summary",
    "format_strategy_memory",
    "summarize_positions_and_pending",
]

_logger = logging.getLogger("goldbot.strategy.service")

_MEMORY_CHAR_LIMIT = 1500
_MEMORY_ITEM_CHAR_LIMIT = 300


@dataclass
class RunContext:
    run_id: str
    account_id: str
    symbol: str
    ea_symbol: str
    timeframe: str
    bar_time: int
    market_context: dict[str, Any]
    candidate_structures: list[dict[str, Any]]
    memory_logs: list[EaRecord]
    memory_prompt: str
    live_state: dict[str, Any]
    specialist_payload: dict[str, Any]
    active_plan: EaRecord | None = None
    bars_by_tf: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    loaded_skills: list[str] = field(default_factory=list)
    tool_call_counts: dict[str, int] = field(default_factory=dict)
    tool_trace: list[dict[str, Any]] = field(default_factory=list)


def _summarize_active_plan(plan: EaRecord | None) -> dict[str, Any] | None:
    """提取当前有效剧本的核心字段供 AI 判断是否仍然有效。"""
    if not isinstance(plan, dict) or not plan.get("plan_id"):
        return None
    raw_payload = plan.get("plan_payload_json")
    payload: dict[str, Any] = {}
    if isinstance(raw_payload, dict):
        payload = raw_payload
    elif isinstance(raw_payload, str) and raw_payload.strip():
        try:
            decoded = json.loads(raw_payload)
            if isinstance(decoded, dict):
                payload = decoded
        except (TypeError, ValueError):
            payload = {}
    expires_at = int(plan.get("expires_at") or 0)
    expires_iso = (
        datetime.fromtimestamp(expires_at, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        if expires_at > 0
        else ""
    )
    return {
        "plan_id": str(plan.get("plan_id", "")),
        "timeframe": str(plan.get("timeframe", "")),
        "bias": str(plan.get("bias", "")).strip().lower(),
        "confidence": int(plan.get("confidence", 0) or 0),
        "entry_zone_low": float(plan.get("entry_zone_low", 0) or 0),
        "entry_zone_high": float(plan.get("entry_zone_high", 0) or 0),
        "allowed_order_types": list(plan.get("allowed_order_types") or []),
        "stop_loss": plan.get("stop_loss"),
        "take_profit_1": plan.get("take_profit_1"),
        "take_profit_2": plan.get("take_profit_2"),
        "invalidation_price": plan.get("invalidation_price"),
        "sl_basis": str(plan.get("sl_basis", "") or ""),
        "tp_basis": str(plan.get("tp_basis", "") or ""),
        "orders_placed": int(plan.get("orders_placed", 0) or 0),
        "max_orders": int(plan.get("max_orders", 1) or 1),
        "active_tickets": list(plan.get("active_tickets") or []),
        "created_at": str(plan.get("created_at", "") or ""),
        "expires_at": expires_at,
        "expires_at_utc": expires_iso,
        "summary": str(payload.get("summary", "") or ""),
        "conditions": str(payload.get("conditions", "") or ""),
        **(
            {
                "gate_trigger_price": float(payload["gate_trigger_price"]),
                "gate_trigger_mode": str(payload.get("gate_trigger_mode") or "touch"),
                "gate_triggered": bool(payload.get("gate_triggered", False)),
            }
            if payload.get("gate_trigger_price")
            else {}
        ),
    }


def format_strategy_memory(logs: list[EaRecord], *, max_chars: int = _MEMORY_CHAR_LIMIT) -> str:
    """格式化最近 4-6 条记忆为 ### STRATEGY_MEMORY，严格截断在 1500 字符内。"""
    if not logs:
        return "### STRATEGY_MEMORY\n(暂无历史复盘记忆)"
    header = "### STRATEGY_MEMORY\n"
    lines: list[str] = []
    used = len(header)
    for entry in logs[:6]:
        created = str(entry.get("created_at", ""))[:19]
        event_type = str(entry.get("event_type", "review"))
        summary = str(entry.get("summary", "")).strip()[:_MEMORY_ITEM_CHAR_LIMIT]
        line = f"- [{created}] ({event_type}) {summary}"
        extra = len(line) + (1 if lines else 0)
        if used + extra > max_chars:
            remaining = max_chars - used - (1 if lines else 0)
            if remaining > 24:
                lines.append(line[:remaining])
            break
        lines.append(line)
        used += extra
    return header + "\n".join(lines)


def build_performance_calibration_summary(
    closed_trades: list[EaRecord],
    recent_plans: list[EaRecord],
    symbol: str,
) -> dict[str, Any]:
    """统计当前品种近期 AI 信号胜率、平均盈亏比、连胜/连损状态与各 Skill 命中表现（Phase 2.3 自校准）。"""
    target_canon = canonicalize_broker_symbol(symbol)
    plans_by_id = {str(p["plan_id"]): p for p in recent_plans if p.get("plan_id")}

    ai_trades: list[EaRecord] = []
    for t in closed_trades:
        strat = str(t.get("strategy", "")).strip().lower()
        comm = str(t.get("comment", "") or "").strip()
        if strat != "ai_signal" and not comm.startswith("GB_ai_signal"):
            continue
        if canonicalize_broker_symbol(str(t.get("symbol") or "")) != target_canon:
            continue
        ai_trades.append(t)
        if len(ai_trades) >= 30:
            break

    total = len(ai_trades)
    if total == 0:
        return {
            "sample_size": 0,
            "win_rate_pct": 0.0,
            "total_profit": 0.0,
            "expectancy": 0.0,
            "streak": 0,
            "by_skill": {},
            "prompt_line": "",
        }

    wins = sum(1 for t in ai_trades if float(t.get("profit", 0) or 0) > 0)
    losses = total - wins
    win_rate = wins / total
    total_profit = sum(float(t.get("profit", 0) or 0) for t in ai_trades)
    win_vals = [float(t.get("profit", 0) or 0) for t in ai_trades if float(t.get("profit", 0) or 0) > 0]
    loss_vals = [float(t.get("profit", 0) or 0) for t in ai_trades if float(t.get("profit", 0) or 0) <= 0]
    avg_win = (sum(win_vals) / len(win_vals)) if win_vals else 0.0
    avg_loss = (sum(loss_vals) / len(loss_vals)) if loss_vals else 0.0
    expectancy = win_rate * avg_win + (1.0 - win_rate) * avg_loss

    # 计算当前连续盈亏（ai_trades 按 close_time DESC 排列）
    streak = 0
    for idx, t in enumerate(ai_trades):
        p = float(t.get("profit", 0) or 0)
        if idx == 0:
            streak = 1 if p > 0 else -1
        elif (streak > 0 and p > 0) or (streak < 0 and p <= 0):
            streak += 1 if streak > 0 else -1
        else:
            break

    by_skill: dict[str, dict[str, Any]] = {}
    for t in ai_trades:
        pid = str(t.get("plan_id") or "")
        plan = plans_by_id.get(pid)
        if not plan:
            continue
        raw_payload = plan.get("plan_payload_json")
        payload = (
            raw_payload
            if isinstance(raw_payload, dict)
            else (json.loads(raw_payload) if isinstance(raw_payload, str) and raw_payload.strip() else {})
        )
        skills = payload.get("skills_used") if isinstance(payload, dict) else None
        if not isinstance(skills, list):
            continue
        won = float(t.get("profit", 0) or 0) > 0
        pnl = float(t.get("profit", 0) or 0)
        for sk in skills:
            sk_name = str(sk).strip()
            if not sk_name:
                continue
            bucket = by_skill.setdefault(sk_name, {"trades": 0, "wins": 0, "profit": 0.0})
            bucket["trades"] += 1
            if won:
                bucket["wins"] += 1
            bucket["profit"] = round(bucket["profit"] + pnl, 2)

    for bucket in by_skill.values():
        bucket["win_rate_pct"] = round((bucket["wins"] / bucket["trades"]) * 100.0, 1) if bucket["trades"] > 0 else 0.0

    streak_text = f"连胜{streak}笔" if streak > 0 else f"连损{abs(streak)}笔"
    skill_bits = [
        f"{k}:{v['wins']}/{v['trades']}({v['win_rate_pct']:.0f}%)"
        for k, v in sorted(by_skill.items(), key=lambda kv: kv[1]["trades"], reverse=True)[:3]
    ]
    skill_clause = f" | Skill命中=[{', '.join(skill_bits)}]" if skill_bits else ""
    caution = "（近期连损，请提高结构共振门槛并收敛激进追单）" if streak <= -3 else ""
    prompt_line = (
        f"近{total}笔AI战绩: 胜率={win_rate * 100:.1f}% ({wins}胜/{losses}负) "
        f"净利={total_profit:+.2f} 期望={expectancy:+.2f} 状态={streak_text}{skill_clause}{caution}"
    )
    return {
        "sample_size": total,
        "wins": wins,
        "losses": losses,
        "win_rate_pct": round(win_rate * 100.0, 1),
        "total_profit": round(total_profit, 2),
        "expectancy": round(expectancy, 2),
        "streak": streak,
        "by_skill": by_skill,
        "prompt_line": prompt_line,
    }


def build_dual_track_memory_prompt(
    *,
    outcome_logs: list[EaRecord],
    review_logs: list[EaRecord],
    calibration_line: str = "",
    max_chars: int = _MEMORY_CHAR_LIMIT,
) -> tuple[list[EaRecord], str]:
    """双轨记忆组装（Phase 2.3）：
    - 独立保留近期真实交易结果（`trade_closed / invalidation / patrol_entry`），绝不被每小时 `keep/hold` 冲刷；
    - 附加近期战略演进与品种历史胜率自校准摘要，总字数严格 <= 1500。
    """
    seen_ids: set[Any] = set()
    merged_logs: list[EaRecord] = []
    for item in [*outcome_logs[:5], *review_logs[:4]]:
        key = item.get("id") or (item.get("created_at"), item.get("event_type"), item.get("summary"))
        if key in seen_ids:
            continue
        seen_ids.add(key)
        merged_logs.append(item)

    if not merged_logs and not calibration_line:
        return [], "### STRATEGY_MEMORY\n(暂无历史复盘记忆)"

    lines: list[str] = ["### STRATEGY_MEMORY"]
    if calibration_line:
        lines.append(f"- [CALIBRATION] {calibration_line}")
    used = sum(len(x) + 1 for x in lines)
    for entry in merged_logs:
        created = str(entry.get("created_at", ""))[:19]
        event_type = str(entry.get("event_type", "review"))
        plan_tag = f" plan={entry['plan_id']}" if entry.get("plan_id") and event_type == "trade_closed" else ""
        summary = str(entry.get("summary", "")).strip()[:_MEMORY_ITEM_CHAR_LIMIT]
        line = f"- [{created}] ({event_type}{plan_tag}) {summary}"
        if used + len(line) + 1 > max_chars:
            rem = max_chars - used - 1
            if rem > 28:
                lines.append(line[:rem])
            break
        lines.append(line)
        used += len(line) + 1
    return merged_logs, "\n".join(lines)


def _is_ai_position(position: dict[str, Any]) -> bool:
    strategy = str(position.get("strategy", "")).strip().lower()
    comment = str(position.get("comment", "")).strip().lower()
    source = str(position.get("source", "")).strip().lower()
    return strategy == "ai_signal" or comment.startswith("gb_ai_signal") or source == "ai"


def summarize_positions_and_pending(
    positions: list[EaRecord],
    commands: list[dict[str, Any]] | None = None,
    symbol: str = "",
) -> dict[str, Any]:
    """聚合 EA 持仓与挂单，合并拆单 _A/_B 并判断保本状态。"""
    sym_upper = symbol.strip().upper()
    open_positions: list[dict[str, Any]] = []
    pending_orders: list[dict[str, Any]] = []
    ai_pending_tickets: list[int] = []
    all_ai_breakeven = True

    for raw in positions:
        pos_sym = str(raw.get("symbol", "")).strip().upper()
        if sym_upper and pos_sym and pos_sym != sym_upper:
            continue
        order_class = str(raw.get("order_class", "")).strip().lower()
        pos_type = str(raw.get("type", "")).strip().upper()
        if not order_class:
            order_class = "pending" if ("LIMIT" in pos_type or "STOP" in pos_type) else "market"

        ticket = int(raw.get("ticket", 0) or 0)
        open_price = float(raw.get("open_price", raw.get("openPrice", 0)) or 0)
        sl = float(raw.get("sl", 0) or 0)
        tp = float(raw.get("tp", 0) or 0)
        lots = float(raw.get("lots", 0) or 0)
        profit = float(raw.get("profit", 0) or 0)
        is_ai = _is_ai_position(raw)
        side_norm = "BUY" if "BUY" in pos_type else "SELL"
        entry: dict[str, Any] = {
            "ticket": ticket,
            "symbol": pos_sym or sym_upper,
            "type": pos_type,
            "direction": side_norm,
            "open_price": open_price,
            "entry_price": open_price,
            "sl": sl,
            "tp": tp,
            "lots": lots,
            "profit": profit,
            "comment": str(raw.get("comment", "")),
            "strategy": str(raw.get("strategy", "")),
            "is_ai": is_ai,
        }
        if order_class == "pending":
            pending_orders.append(entry)
            if is_ai and ticket > 0:
                ai_pending_tickets.append(ticket)
        else:
            side = "BUY" if "BUY" in pos_type else "SELL"
            is_be = (sl >= open_price > 0) if side == "BUY" else (0 < sl <= open_price)
            entry["is_breakeven"] = is_be
            if is_ai and not is_be:
                all_ai_breakeven = False
            open_positions.append(entry)

    inflight_commands = [
        {
            "command_id": cmd.get("command_id"),
            "action": cmd.get("action"),
            "status": cmd.get("status"),
            "symbol": cmd.get("symbol"),
        }
        for cmd in (commands or [])
        if str(cmd.get("status", "")).lower() in ("queued", "delivered")
    ]
    return {
        "open_positions": open_positions,
        "pending_orders": pending_orders,
        "ai_pending_tickets": sorted(set(ai_pending_tickets)),
        "has_open_ai_positions": any(p["is_ai"] for p in open_positions),
        "all_ai_positions_breakeven": all_ai_breakeven,
        "inflight_commands": inflight_commands,
    }


def _enrich_bars_with_atr(raw_bars: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], float, float]:
    """为缺失 atr 字段的 K 线补算 ATR(14)，返回 (带 atr 的 bars, 最新 ATR, 历史平均 ATR)。"""
    if not raw_bars:
        return [], 0.0, 0.0
    sliced = raw_bars[-40:]
    highs = [float(b.get("high", 0) or 0) for b in sliced]
    lows = [float(b.get("low", 0) or 0) for b in sliced]
    closes = [float(b.get("close", 0) or 0) for b in sliced]
    computed = _compute_atr(highs, lows, closes, 14) if len(sliced) >= 15 else []
    enriched: list[dict[str, Any]] = []
    valid_vals: list[float] = []
    for idx, bar in enumerate(sliced):
        existing = bar.get("atr", bar.get("ATR"))
        val = 0.0
        if existing is not None:
            try:
                fval = float(existing)
                if math.isfinite(fval) and fval > 0:
                    val = fval
            except (TypeError, ValueError):
                val = 0.0
        if val <= 0 and idx < len(computed) and math.isfinite(computed[idx]) and computed[idx] > 0:
            val = float(computed[idx])
        item = dict(bar)
        if val > 0:
            item["atr"] = val
            valid_vals.append(val)
        enriched.append(item)
    latest_atr = valid_vals[-1] if valid_vals else 0.0
    hist_vals = valid_vals[:-1]
    avg_atr = (sum(hist_vals) / len(hist_vals)) if hist_vals else latest_atr
    return enriched, latest_atr, avg_atr


def build_market_regime_summary(
    *,
    symbol: str,
    tick: dict[str, Any] | None,
    heartbeat: dict[str, Any] | None,
    bars_by_tf: dict[str, list[dict[str, Any]]] | None = None,
    now_iso: str | None = None,
) -> dict[str, Any]:
    """汇总当前品种的时段窗口、流动性、点差成本比与波动率扩张状态。"""
    tick_map = tick or {}
    hb_map = heartbeat or {}
    bars_map = bars_by_tf or {}
    resolved_now = now_iso or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    m30_enriched, m30_latest_atr, m30_avg_atr = _enrich_bars_with_atr(bars_map.get("M30") or [])
    _, h1_latest_atr, _ = _enrich_bars_with_atr(bars_map.get("H1") or [])

    market_open_raw = hb_map.get("market_open")
    trade_allowed_raw = hb_map.get("is_trade_allowed")
    raw_tick_time = str(tick_map.get("time") or "")
    iso_tick_time = raw_tick_time if "-" in raw_tick_time else ""
    last_tick_at = (
        tick_map.get("updated_at")
        or tick_map.get("received_at")
        or iso_tick_time
        or hb_map.get("updated_at")
        or hb_map.get("received_at")
        or resolved_now
    )
    spread = float(tick_map.get("spread", 0) or 0)
    bid = float(tick_map.get("bid", 0) or 0)
    ask = float(tick_map.get("ask", 0) or 0)

    filters = evaluate_market_filters(
        {
            "now": resolved_now,
            "symbol": symbol,
            "runtime": {
                "marketOpen": True if market_open_raw is None else bool(market_open_raw),
                "isTradeAllowed": True if trade_allowed_raw is None else bool(trade_allowed_raw),
                "lastTickAt": str(last_tick_at),
            },
            "state": {
                "tick": {
                    "symbol": symbol,
                    "bid": bid if bid > 0 else 1.0,
                    "ask": ask if ask > 0 else 1.0,
                    "spread": spread,
                    "maxSpread": tick_map.get("max_spread") or hb_map.get("max_spread"),
                },
                "bars": {"M30": m30_enriched},
            },
        }
    )

    spread_limit = float(
        tick_map.get("max_spread")
        or hb_map.get("max_spread")
        or max_spread_for_market_filter(symbol)
        or 0
    )
    spread_price = abs(ask - bid) if (ask > 0 and bid > 0) else 0.0
    atr_ratio = (m30_latest_atr / m30_avg_atr) if (m30_latest_atr > 0 and m30_avg_atr > 0) else 1.0
    spread_to_h1_atr_pct = (
        round((spread_price / h1_latest_atr) * 100.0, 2)
        if (spread_price > 0 and h1_latest_atr > 0)
        else 0.0
    )

    return {
        "blocked": bool(filters["blocked"]),
        "blocking_reasons": [item["code"] for item in filters["blocking"]],
        "warnings": [item["code"] for item in filters["warnings"]],
        "spread": spread,
        "spread_limit": round(spread_limit, 4) if spread_limit > 0 else 0.0,
        "spread_ratio": round(spread / spread_limit, 3) if (spread > 0 and spread_limit > 0) else 0.0,
        "spread_to_h1_atr_pct": spread_to_h1_atr_pct,
        "m30_atr_expansion_ratio": round(atr_ratio, 2),
    }


class StrategicReviewService:
    """战略周期收线触发主服务（Spec §4.2 / §6）。"""

    def __init__(
        self,
        *,
        store: EaStore,
        state_manager: StrategyPlanStateManager,
        pi_client: PiClient,
        htf_cache: HtfStructureRefreshService,
        on_patrol_catchup: Callable[[str, str], Awaitable[Any]] | None = None,
        position_monitor: Any = None,
        macro_events: MacroEventService | None = None,
        events: Any = None,
        feishu: Any = None,
        skill_registry: StrategySkillRegistry | None = None,
        tool_registry: StrategyToolRegistry | None = None,
        max_concurrency: int | None = None,
    ) -> None:
        self._store = store
        self._state_manager = state_manager
        self._pi = pi_client
        self._htf = htf_cache
        self._on_patrol_catchup = on_patrol_catchup
        self._position_monitor = position_monitor
        self._macro_events = macro_events or MacroEventService(store)
        self._events = events
        self._feishu = feishu
        self._skill_registry = skill_registry or StrategySkillRegistry()
        self._tool_registry = tool_registry or create_default_strategy_tool_registry(self._skill_registry)
        resolved_conc = max_concurrency or max(
            1, int(os.environ.get("GB_STRATEGIC_MAX_CONCURRENCY", "2") or "2")
        )
        self._review_semaphore = asyncio.Semaphore(resolved_conc)
        self._symbol_locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._runs: dict[str, RunContext] = {}
        self._adhoc_runs: dict[str, RunContext] = {}
        self._bg_tasks: set[asyncio.Task[Any]] = set()

    @property
    def skill_registry(self) -> StrategySkillRegistry:
        return self._skill_registry

    @property
    def tool_registry(self) -> StrategyToolRegistry:
        return self._tool_registry

    async def execute_strategy_tool(
        self,
        ctx: RunContext,
        tool_name: str,
        args: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """执行战略层 ReAct 扩展策略工具（含调用上限与结构槽位动态注册）。"""
        return await self._tool_registry.execute(tool_name, ctx, args or {})

    def get_run_context(self, run_id: str) -> RunContext | None:
        return self._runs.get(run_id) or self._adhoc_runs.get(run_id)

    async def resolve_context(
        self,
        *,
        run_id: str | None = None,
        account_id: str = "",
        symbol: str = "",
        timeframe: str = "H1",
        bar_time: int | str = 0,
    ) -> RunContext:
        if run_id:
            existing = self._runs.get(run_id) or self._adhoc_runs.get(run_id)
            if existing is not None:
                return existing
        bar_sec = int(bar_time) if isinstance(bar_time, int) else (
            normalize_bar_time(bar_time) if bar_time else int(time.time())
        )
        active_plan = await self._state_manager.get_current_plan_for_invalidation(
            account_id, symbol.strip().upper()
        )
        ctx = await self._build_run_context(
            run_id=run_id or f"ad_hoc_{account_id}_{symbol}",
            account_id=account_id,
            symbol=symbol,
            timeframe=timeframe,
            bar_time_sec=bar_sec,
            active_plan=active_plan,
        )
        if run_id:
            if len(self._adhoc_runs) >= 16:
                oldest_key = next(iter(self._adhoc_runs))
                self._adhoc_runs.pop(oldest_key, None)
            self._adhoc_runs[run_id] = ctx
        return ctx

    async def validate_submission(
        self,
        *,
        run_id: str | None = None,
        account_id: str = "",
        symbol: str = "",
        proposal: dict[str, Any],
    ) -> dict[str, Any]:
        ctx = self.get_run_context(run_id or "")
        if ctx is None and account_id and symbol:
            ctx = await self.resolve_context(
                run_id=run_id, account_id=account_id, symbol=symbol
            )
        active_plan_status = str(proposal.get("active_plan_status") or "").strip().lower()
        if active_plan_status == "keep":
            active = ctx.active_plan if ctx is not None else None
            expires_at = int(active.get("expires_at") or 0) if isinstance(active, dict) else 0
            if active is None or expires_at <= int(time.time()):
                return {
                    "passed": False,
                    "error": (
                        "当前没有未超过 3 个开盘日上限的有效剧本可沿用，请重新评估市场并提交新剧本"
                        "（active_plan_status 设为 'none' 或 'invalidate'）"
                    ),
                    "terminate": False,
                }
            kept_payload = {
                "active_plan_status": "keep",
                "kept_plan_id": str(active["plan_id"]),
                "bias": str(active.get("bias") or "hold").strip().lower(),
                "confidence": int(proposal.get("confidence", active.get("confidence", 0)) or 0),
                "summary": str(proposal.get("summary") or "沿用当前有效剧本"),
            }
            return {"passed": True, "terminate": True, "error": None, "plan": kept_payload}

        candidates = ctx.candidate_structures if ctx is not None else None
        result = validate_strategy_plan(
            proposal,
            candidate_structures=candidates,
            strict_structure=bool(candidates),
        )
        if not result["passed"]:
            return result
        normalized = self._normalize_approved_proposal(proposal)
        return {"passed": True, "terminate": True, "error": None, "plan": normalized}

    async def run_review(
        self,
        account_id: str,
        symbol: str,
        timeframe: str,
        bar_time: str,
    ) -> dict[str, Any]:
        tf_upper = timeframe.strip().upper()
        sym_upper = symbol.strip().upper()
        lock_key = (account_id.strip().upper(), sym_upper)
        sym_lock = self._symbol_locks.get(lock_key)
        if sym_lock is None:
            sym_lock = asyncio.Lock()
            self._symbol_locks[lock_key] = sym_lock

        # 同品种串行 + 跨品种并发信号量限流，避免整点 :00 多品种同时打爆 pi-runtime 触发 HTTP 504
        async with sym_lock:
            async with self._review_semaphore:
                return await self._run_review_locked(account_id, sym_upper, tf_upper, bar_time)

    async def _run_review_locked(
        self,
        account_id: str,
        sym_upper: str,
        tf_upper: str,
        bar_time: str,
    ) -> dict[str, Any]:
        started_mono = time.monotonic()
        bar_time_sec = normalize_bar_time(bar_time)
        # run_id 会作为 pi-runtime 的请求标识，对方校验 /^[\w-]{1,128}$/；
        # 经纪商品种名常带 '#'（GOLDM# / SILVERM#），直接拼进去会被判 400 invalid_strategic_request，
        # 导致战略层永远跑不起来。这里统一把非 \w- 字符折成下划线。
        safe_symbol = "".join(ch if (ch.isalnum() or ch in "_-") else "_" for ch in sym_upper)
        run_id = f"run_{account_id}_{safe_symbol}_{tf_upper}_{bar_time_sec}"

        previous_active = await self._state_manager.get_active_plan(account_id, sym_upper)
        previous_id = str(previous_active["plan_id"]) if previous_active else None
        await self._state_manager.set_refreshing(account_id, sym_upper, ttl_seconds=600)
        if previous_id is not None:
            await self._store.update_strategy_plan_status(previous_id, "refreshing")

        utc_offset_seconds = await self._broker_utc_offset(account_id)

        ctx = await self._build_run_context(
            run_id=run_id,
            account_id=account_id,
            symbol=sym_upper,
            timeframe=tf_upper,
            bar_time_sec=bar_time_sec,
            active_plan=previous_active,
        )
        self._runs[run_id] = ctx

        try:
            prompt = self._build_strategic_prompt(ctx)
            appendix = self._skill_registry.render_strategic_appendix(
                symbol=sym_upper, timeframe=tf_upper
            )
            allowed_tools = self._skill_registry.enabled_tool_names(
                symbol=sym_upper, timeframe=tf_upper
            )
            extra_tools = self._tool_registry.to_pi_descriptors(allowed_tools)
            strategic_payload: dict[str, Any] = {
                "account_id": account_id,
                "symbol": sym_upper,
                "timeframe": tf_upper,
                "bar_time": bar_time_sec,
                "run_id": run_id,
                "prompt": prompt,
                "include_trace": True,
            }
            if appendix:
                strategic_payload["system_prompt_appendix"] = appendix
            if extra_tools:
                strategic_payload["extra_tools"] = extra_tools
            response = await self._pi.run_strategic_agent(strategic_payload)
            raw_plan = response.get("plan")
            if not isinstance(raw_plan, dict):
                raise RuntimeError("pi-runtime did not return a valid strategy plan")

            raw_trace = response.get("trace")
            raw_usage = response.get("usage")
            raw_timing = response.get("timing")
            pi_trace: dict[str, Any] = raw_trace if isinstance(raw_trace, dict) else {}
            pi_usage: dict[str, Any] = raw_usage if isinstance(raw_usage, dict) else {}
            pi_timing: dict[str, Any] = raw_timing if isinstance(raw_timing, dict) else {}
            duration_ms = int(
                pi_timing.get("durationMs") or round((time.monotonic() - started_mono) * 1000)
            )

            active_plan_status = str(raw_plan.get("active_plan_status") or "").strip().lower()
            if active_plan_status == "keep" and previous_active is not None and previous_id is not None:
                prev_expires = int(previous_active.get("expires_at") or 0)
                if prev_expires <= int(time.time()):
                    await self._store.update_strategy_plan_status(previous_id, "expired")
                    raise RuntimeError("active plan exceeded 3-trading-day hard limit")

                await self._store.update_strategy_plan_status(previous_id, "active")
                kept_plan = await self._store.get_strategy_plan(previous_id) or {
                    **previous_active,
                    "status": "active",
                }
                kept_plan["status"] = "active"
                await self._state_manager.sync_plan(kept_plan)
                await self._state_manager.clear_refreshing(account_id, sym_upper)

                review_summary = str(raw_plan.get("summary") or f"{tf_upper} 战略复盘沿用当前有效剧本")
                await self._store.save_strategy_memory_log(
                    {
                        "account_id": account_id,
                        "symbol": sym_upper,
                        "plan_id": previous_id,
                        "event_type": "strategic_review",
                        "summary": f"[沿用有效剧本] {review_summary}"[:_MEMORY_ITEM_CHAR_LIMIT],
                    }
                )
                await self._persist_run_trace(
                    ctx=ctx,
                    status="keep",
                    plan_id=previous_id,
                    pi_trace=pi_trace,
                    pi_usage=pi_usage,
                    duration_ms=duration_ms,
                )
                self._emit_agent_event(
                    account_id=account_id,
                    event_type="strategic_plan_kept",
                    payload={"symbol": sym_upper, "plan_id": previous_id, "summary": review_summary},
                )
                return {
                    "status": "ok",
                    "plan": kept_plan,
                    "kept_existing_plan": True,
                    "superseded_count": 0,
                    "cancelled_pending_tickets": [],
                    "closed_reverse_tickets": [],
                    "patrol_catchup_triggered": False,
                    "skills_used": list(ctx.loaded_skills),
                    "strategy_tools_used": list(ctx.tool_trace),
                }

            plan_record = self._build_plan_record(
                ctx,
                raw_plan,
                utc_offset_seconds=utc_offset_seconds,
                pi_trace=pi_trace,
                pi_usage=pi_usage,
            )
            base_pid = str(plan_record["plan_id"])
            if await self._store.get_strategy_plan(base_pid) is not None:
                rev_seq = 2
                while await self._store.get_strategy_plan(f"{base_pid}_r{rev_seq}") is not None:
                    rev_seq += 1
                plan_record["plan_id"] = f"{base_pid}_r{rev_seq}"
            if previous_active is None:
                prev_status = "expired"
            elif active_plan_status == "invalidate":
                prev_status = "invalidated"
            else:
                prev_status = "superseded"
            superseded_plans = await self._state_manager.commit_new_plan(
                plan_record, previous_status=prev_status
            )

            review_summary = str(raw_plan.get("summary") or f"{tf_upper} 战略复盘生成 {plan_record['bias']} 剧本")
            await self._store.save_strategy_memory_log(
                {
                    "account_id": account_id,
                    "symbol": sym_upper,
                    "plan_id": plan_record["plan_id"],
                    "event_type": "strategic_review",
                    "summary": review_summary[:_MEMORY_ITEM_CHAR_LIMIT],
                }
            )
            await self._persist_run_trace(
                ctx=ctx,
                status="ok",
                plan_id=str(plan_record["plan_id"]),
                pi_trace=pi_trace,
                pi_usage=pi_usage,
                duration_ms=duration_ms,
            )

            cancelled_tickets = await self._cancel_superseded_pending_orders(
                account_id=account_id,
                ea_symbol=ctx.ea_symbol,
                superseded_plans=superseded_plans,
                live_pending_tickets=ctx.live_state["ai_pending_tickets"],
                open_market_tickets={
                    int(p["ticket"])
                    for p in ctx.live_state["open_positions"]
                    if int(p.get("ticket", 0) or 0) > 0
                },
            )

            closed_reverse_tickets: list[int] = []
            if (
                self._position_monitor is not None
                and plan_record["bias"] in ("buy", "sell")
                and ctx.live_state["open_positions"]
            ):
                closed_reverse_tickets = await self._position_monitor.close_reversed_ai_positions(
                    account_id=account_id,
                    symbol=sym_upper,
                    new_bias=str(plan_record["bias"]),
                    ea_symbol=ctx.ea_symbol,
                    open_positions=ctx.live_state["open_positions"],
                )

            catchup_triggered = False
            if (
                not cancelled_tickets
                and not closed_reverse_tickets
                and plan_record["bias"] in ("buy", "sell")
                and self._on_patrol_catchup is not None
            ):
                catchup_triggered = True
                self._schedule_bg(self._on_patrol_catchup(account_id, sym_upper))

            self._emit_agent_event(
                account_id=account_id,
                event_type="strategic_plan_committed",
                payload={
                    "symbol": sym_upper,
                    "plan_id": plan_record["plan_id"],
                    "bias": plan_record["bias"],
                    "confidence": plan_record["confidence"],
                    "summary": review_summary,
                },
            )

            return {
                "status": "ok",
                "plan": plan_record,
                "kept_existing_plan": False,
                "previous_plan_status": prev_status if superseded_plans else None,
                "superseded_count": len(superseded_plans),
                "cancelled_pending_tickets": cancelled_tickets,
                "closed_reverse_tickets": closed_reverse_tickets,
                "patrol_catchup_triggered": catchup_triggered,
                "skills_used": list(ctx.loaded_skills),
                "strategy_tools_used": list(ctx.tool_trace),
            }
        except Exception as err:
            _logger.exception(
                "strategic review failed account=%s symbol=%s tf=%s",
                account_id,
                sym_upper,
                tf_upper,
            )
            await self._state_manager.clear_refreshing(account_id, sym_upper)
            restored_id: str | None = None
            if previous_id is not None and previous_active is not None:
                expires = int(previous_active.get("expires_at", 0) or 0)
                if expires > int(time.time()):
                    current = await self._store.get_strategy_plan(previous_id)
                    if current is not None and str(current.get("status", "")).lower() == "refreshing":
                        await self._store.update_strategy_plan_status(previous_id, "active")
                        restored = await self._store.get_strategy_plan(previous_id)
                        if restored is not None:
                            await self._state_manager.sync_plan(restored)
                            restored_id = previous_id
            try:
                await self._store.save_strategy_memory_log(
                    {
                        "account_id": account_id,
                        "symbol": sym_upper,
                        "plan_id": None,
                        "event_type": "strategic_review_failed",
                        "summary": f"{tf_upper} 战略复盘失败：{err}"[:_MEMORY_ITEM_CHAR_LIMIT],
                    }
                )
                await self._persist_run_trace(
                    ctx=ctx,
                    status="error",
                    plan_id=restored_id,
                    pi_trace={},
                    pi_usage={},
                    duration_ms=round((time.monotonic() - started_mono) * 1000),
                    error_text=str(err),
                )
            except Exception:
                # 观测失败不能掩盖原始错误
                pass
            self._notify_failure(account_id, sym_upper, tf_upper, err)
            return {
                "status": "error",
                "error": str(err),
                "restored_plan_id": restored_id,
            }
        finally:
            self._runs.pop(run_id, None)

    async def _broker_utc_offset(self, account_id: str) -> int:
        """券商服务器时间相对 UTC 的偏移（秒）；读不到心跳时返回 0。"""
        try:
            heartbeat = await self._store.get_heartbeat(account_id) or {}
        except Exception:
            return 0
        return broker_clock_offset_seconds(str(heartbeat.get("server_time") or ""))

    async def _build_run_context(
        self,
        *,
        run_id: str,
        account_id: str,
        symbol: str,
        timeframe: str,
        bar_time_sec: int,
        active_plan: EaRecord | None = None,
    ) -> RunContext:
        sym_upper = symbol.strip().upper()
        tf_upper = timeframe.strip().upper()
        close_end_ts = compute_close_end_ts(tf_upper, bar_time_sec)
        market_ctx = await self._htf.get_or_refresh_context(
            account_id, sym_upper, trigger_timeframe=tf_upper, bar_time=str(bar_time_sec)
        )

        # 双轨记忆（近期交易盈亏/失效结果独立分池，绝不被每小时 strategic_review 挤出）+ 历史战绩自校准
        outcome_logs = await self._store.get_recent_memory_logs(
            account_id,
            sym_upper,
            limit=5,
            event_types=("trade_closed", "invalidation", "patrol_entry"),
        )
        review_logs = await self._store.get_recent_memory_logs(
            account_id,
            sym_upper,
            limit=4,
            event_types=("strategic_review", "strategic_review_failed"),
        )
        closed_trades = await self._store.list_closed_trades(account_id, limit=50)
        recent_plans = await self._store.list_strategy_plans(account_id, sym_upper, limit=30)
        perf_calibration = build_performance_calibration_summary(
            closed_trades, recent_plans, sym_upper
        )
        memory_logs, memory_prompt = build_dual_track_memory_prompt(
            outcome_logs=outcome_logs,
            review_logs=review_logs,
            calibration_line=str(perf_calibration.get("prompt_line") or ""),
        )
        if not memory_logs:
            fallback_logs = await self._store.get_recent_memory_logs(account_id, sym_upper, limit=6)
            if fallback_logs:
                memory_logs = fallback_logs
                memory_prompt = format_strategy_memory(fallback_logs)

        positions = await self._store.get_positions(account_id, sym_upper)
        commands = await self._store.list_commands(account_id)
        live_summary = summarize_positions_and_pending(positions, commands, symbol=sym_upper)

        registration = (await self._store.get_registration(account_id)) or {}
        heartbeat = (await self._store.get_heartbeat(account_id)) or {}
        tick = (await self._store.get_latest_tick(account_id, sym_upper)) or {}
        ea_symbol = await self._resolve_ea_symbol(account_id, sym_upper, tick, positions)

        full_bars_by_tf: dict[str, list[dict[str, Any]]] = {}
        bars_payload: dict[str, Any] = {}
        for tf in ("D1", "H4", "H1", "M30", "M15"):
            raw_tf_bars = await load_bars_ascending(self._store, account_id, sym_upper, tf, limit=450)
            tf_bars = align_bars_to_close_boundary(
                raw_tf_bars,
                tf,
                trigger_timeframe=tf_upper,
                close_end_ts=close_end_ts,
            )
            full_bars_by_tf[tf] = tf_bars
            bars_payload[tf] = tf_bars[-120:]
        # 额外加载 EA M5 细粒度 K 线供 scan_step_ladder 筹码分布精算，不注入 specialist prompt 零额外 token
        raw_m5_bars = await load_bars_ascending(self._store, account_id, sym_upper, "M5", limit=600)
        if raw_m5_bars:
            full_bars_by_tf["M5"] = align_bars_to_close_boundary(
                raw_m5_bars,
                "M5",
                trigger_timeframe=tf_upper,
                close_end_ts=close_end_ts,
            )

        # 战略分析不考虑账户浮亏情况：以 balance 作为资金基准，避免账户浮亏导致误判回撤拒单
        balance = float(heartbeat.get("balance", 0) or 0)
        effective_capital = balance if balance > 0 else float(heartbeat.get("equity", 0) or 0)
        active_plan_summary = _summarize_active_plan(active_plan)

        market_regime = build_market_regime_summary(
            symbol=sym_upper,
            tick=tick,
            heartbeat=heartbeat,
            bars_by_tf=full_bars_by_tf,
        )
        h1_ind = (market_ctx.get("indicators") or {}).get("H1") or {}
        h1_atr = float(h1_ind.get("atr", 0) or 0)
        normalized_tick = normalize_tick_spread(
            sym_upper,
            bid=float(tick.get("bid", 0) or 0),
            ask=float(tick.get("ask", 0) or 0),
            raw_spread_points=float(tick.get("spread", 0) or 0),
            h1_atr=h1_atr,
        )
        economic_events = await self._macro_events.get_window(sym_upper)
        cross_asset_ctx = await build_cross_asset_context(self._store, account_id, sym_upper)

        currency = str(registration.get("currency") or heartbeat.get("currency") or "USD").strip() or "USD"
        leverage = int(registration.get("leverage") or heartbeat.get("leverage") or 100)

        live_state = {
            **live_summary,
            "active_plan": active_plan_summary,
            "market_regime": market_regime,
            "economic_events": economic_events,
            "cross_asset_context": cross_asset_ctx,
            "performance_calibration": perf_calibration,
            "account": {
                "account_id": account_id,
                "balance": balance,
                "equity": effective_capital,
                "margin": float(heartbeat.get("margin", 0) or 0),
                "free_margin": effective_capital,
                "currency": currency,
                "leverage": leverage,
                "market_open": heartbeat.get("market_open"),
                "is_trade_allowed": heartbeat.get("is_trade_allowed"),
            },
            "tick": normalized_tick,
        }
        specialist_payload = {
            "symbol": sym_upper,
            "market": {"symbol": sym_upper, **normalized_tick},
            "account": live_state["account"],
            "indicators": market_ctx.get("indicators", {}),
            "bars": bars_payload,
            "positions": live_summary["open_positions"],
        }
        return RunContext(
            run_id=run_id,
            account_id=account_id,
            symbol=sym_upper,
            ea_symbol=ea_symbol,
            timeframe=tf_upper,
            bar_time=bar_time_sec,
            market_context=market_ctx,
            candidate_structures=list(market_ctx.get("candidate_structures") or []),
            memory_logs=memory_logs,
            memory_prompt=memory_prompt,
            live_state=live_state,
            specialist_payload=specialist_payload,
            active_plan=active_plan,
            bars_by_tf=full_bars_by_tf,
        )

    async def _resolve_ea_symbol(
        self,
        account_id: str,
        symbol_upper: str,
        tick: EaRecord,
        positions: list[EaRecord],
    ) -> str:
        for item in positions:
            raw = str(item.get("symbol", "")).strip()
            if raw and raw.upper() == symbol_upper:
                return raw
        raw_tick = str(tick.get("symbol", "")).strip()
        if raw_tick and raw_tick.upper() == symbol_upper:
            return raw_tick
        for raw_sym in await self._store.list_symbols(account_id):
            if raw_sym.strip().upper() == symbol_upper:
                return raw_sym.strip()
        return symbol_upper

    @staticmethod
    def _build_strategic_prompt(ctx: RunContext) -> str:
        active_summary = _summarize_active_plan(ctx.active_plan)
        if active_summary is not None:
            active_block = (
                "### ACTIVE_PLAN（当前有效剧本，最长有效至 3 个开盘日上限）\n"
                f"{json.dumps(active_summary, ensure_ascii=False)}\n"
                "剧本有效性判定规则：\n"
                "1. 必须先基于最新结构判断上述 ACTIVE_PLAN 是否仍然有效；\n"
                "2. 若原剧本逻辑、方向与结构位仍成立，调用 submit_strategy_plan 并设 "
                "active_plan_status='keep'（沿用原剧本，保持原有效期上限与挂单）；\n"
                "3. 若原剧本已失效或需切换新计划，设 active_plan_status='invalidate'，"
                "系统将修改原剧本状态为 invalidated 并启用本次新剧本（无机会则 bias='hold'）。\n"
            )
        else:
            active_block = (
                "### ACTIVE_PLAN\n"
                "(当前无有效剧本，或上一剧本已超 3 个开盘日硬上限自动失效；"
                "提交新剧本时请设 active_plan_status='none')\n"
            )
        return (
            f"请为账户 {ctx.account_id} 品种 {ctx.symbol} 执行 {ctx.timeframe} 战略复盘并产出结构化交易剧本。\n"
            f"收线时间戳：{ctx.bar_time}\n"
            f"当前实时盘口：{json.dumps(ctx.live_state['tick'], ensure_ascii=False)}\n"
            f"{active_block}"
            f"{ctx.memory_prompt}\n"
            "要求：先调用 get_market_structure / get_live_state（及按需并行调用 3 专员工具与策略补充工具："
            "load_skill / scan_harmonic_patterns / scan_step_ladder / scan_smc_structure / scan_chanlun_wave），"
            "战略分析与订单规划不需要考虑账户浮亏/净值回撤情况（仅基于市场结构、技术形态与盈亏比做决策），"
            "严格从候选结构槽位 ID（含策略工具自动注册的 registered_structure_ids）"
            "选取 SL/TP（禁用任何公式与 ATR/points），"
            "确保区间中点与最不利边界同时满足 TP1 R:R >= 1.0 且 TP2 R:R >= 1.5（否则提交 hold），"
            "最后调用 submit_strategy_plan 提交。"
        )

    @staticmethod
    def _normalize_approved_proposal(proposal: dict[str, Any]) -> dict[str, Any]:
        bias = str(proposal.get("bias", "hold")).strip().lower()
        normalized = dict(proposal)
        normalized["bias"] = bias
        if bias == "hold":
            normalized["allowed_order_types"] = []
            normalized.setdefault("entry_zone_low", 0.0)
            normalized.setdefault("entry_zone_high", 0.0)
            normalized.setdefault("stop_loss", None)
            normalized.setdefault("take_profit_1", None)
            normalized.setdefault("take_profit_2", None)
            normalized.setdefault("invalidation_price", None)
            normalized.setdefault("sl_basis", "hold_no_setup")
            normalized.setdefault("tp_basis", "hold_no_setup")
            normalized.pop("gate_trigger_price", None)
            normalized.pop("gate_trigger_mode", None)
        else:
            default_orders = (
                ["MARKET", "BUY_LIMIT", "BUY_STOP"]
                if bias == "buy"
                else ["MARKET", "SELL_LIMIT", "SELL_STOP"]
            )
            allowed = proposal.get("allowed_order_types") or default_orders
            normalized["allowed_order_types"] = list(allowed)
            gate_raw = proposal.get("gate_trigger_price")
            if gate_raw is not None and float(gate_raw or 0) > 0:
                normalized["gate_trigger_price"] = float(gate_raw)
                raw_mode = str(proposal.get("gate_trigger_mode") or "touch").strip().lower()
                normalized["gate_trigger_mode"] = (
                    raw_mode if raw_mode in ("touch", "close_beyond") else "touch"
                )
            else:
                normalized.pop("gate_trigger_price", None)
                normalized.pop("gate_trigger_mode", None)
        return normalized

    @staticmethod
    def _build_plan_record(
        ctx: RunContext,
        approved: dict[str, Any],
        *,
        utc_offset_seconds: int = 0,
        pi_trace: dict[str, Any] | None = None,
        pi_usage: dict[str, Any] | None = None,
    ) -> EaRecord:
        bias = str(approved.get("bias", "hold")).strip().lower()
        plan_id = f"plan_{ctx.account_id.strip().upper()}_{ctx.symbol}_{ctx.timeframe}_{ctx.bar_time}"
        # 剧本过期交由后续战略层 AI 复盘判定，但硬上限不得超过 3 个开盘日。
        # 取 max(收线真实 UTC, 当前 UTC) 作为起算点，避免跨日切/周末休市时缩短有效窗口。
        close_utc = bar_close_utc(ctx.timeframe, ctx.bar_time, utc_offset_seconds)
        anchor_utc = max(close_utc, int(time.time()))
        expires_at = compute_plan_max_expires_at(
            anchor_utc,
            trading_days=MAX_PLAN_TRADING_DAYS,
            utc_offset_seconds=utc_offset_seconds,
        )
        payload: dict[str, Any] = {
            "summary": approved.get("summary", ""),
            "conditions": approved.get("conditions", ""),
            "ea_symbol": ctx.ea_symbol,
            "run_id": ctx.run_id,
            "skills_used": list(ctx.loaded_skills),
            "strategy_tools_used": list(ctx.tool_trace),
        }
        if pi_usage:
            payload["token_usage"] = dict(pi_usage)
        if pi_trace and pi_trace.get("turns"):
            payload["turns"] = int(pi_trace["turns"])
        gate_price = float(approved.get("gate_trigger_price") or 0)
        if bias in ("buy", "sell") and gate_price > 0:
            payload["gate_trigger_price"] = gate_price
            payload["gate_trigger_mode"] = str(approved.get("gate_trigger_mode") or "touch")
            payload["gate_triggered"] = False
        return {
            "plan_id": plan_id,
            "account_id": ctx.account_id.strip().upper(),
            "symbol": ctx.symbol,
            "timeframe": ctx.timeframe,
            "bar_time": ctx.bar_time,
            "status": "active",
            "bias": bias,
            "confidence": int(approved.get("confidence", 0) or 0),
            "entry_zone_low": float(approved.get("entry_zone_low", 0) or 0),
            "entry_zone_high": float(approved.get("entry_zone_high", 0) or 0),
            "allowed_order_types": list(approved.get("allowed_order_types") or []),
            "stop_loss": approved.get("stop_loss"),
            "take_profit_1": approved.get("take_profit_1"),
            "take_profit_2": approved.get("take_profit_2"),
            "invalidation_price": approved.get("invalidation_price"),
            "sl_basis": str(approved.get("sl_basis", "") or ""),
            "tp_basis": str(approved.get("tp_basis", "") or ""),
            "max_orders": 1,
            "orders_placed": 0,
            "active_tickets": [],
            "expires_at": expires_at,
            "plan_payload_json": payload,
        }

    async def _cancel_superseded_pending_orders(
        self,
        *,
        account_id: str,
        ea_symbol: str,
        superseded_plans: list[EaRecord],
        live_pending_tickets: list[int],
        open_market_tickets: set[int],
    ) -> list[int]:
        tickets: set[int] = set(t for t in live_pending_tickets if t > 0)
        for old in superseded_plans:
            raw_tickets = old.get("active_tickets") or []
            if isinstance(raw_tickets, str):
                try:
                    raw_tickets = json.loads(raw_tickets)
                except (TypeError, ValueError):
                    raw_tickets = []
            for t in raw_tickets:
                try:
                    tid = int(t)
                except (TypeError, ValueError):
                    continue
                if tid > 0 and tid not in open_market_tickets:
                    tickets.add(tid)

        cancelled: list[int] = []
        for tid in sorted(tickets):
            await self._store.enqueue_command(
                account_id,
                {
                    "command_id": f"cancel_superseded_{account_id}_{ea_symbol}_{tid}_{int(time.time())}",
                    "action": "CANCEL_PENDING",
                    "symbol": ea_symbol,
                    "ticket": tid,
                    "strategy": "ai_signal",
                    "source": "strategic_supersede",
                    "reason": "superseded_by_new_strategic_plan",
                },
            )
            cancelled.append(tid)
        return cancelled

    async def _persist_run_trace(
        self,
        *,
        ctx: RunContext,
        status: str,
        plan_id: str | None,
        pi_trace: dict[str, Any],
        pi_usage: dict[str, Any],
        duration_ms: int,
        error_text: str = "",
    ) -> None:
        merged_tools: list[dict[str, Any]] = []
        pi_calls = pi_trace.get("toolCalls")
        if isinstance(pi_calls, list) and pi_calls:
            merged_tools.extend(c for c in pi_calls if isinstance(c, dict))
        if ctx.tool_trace:
            merged_tools.extend({"source": "strategy_tool", **t} for t in ctx.tool_trace)

        await self._store.save_strategic_run_trace(
            {
                "run_id": ctx.run_id,
                "account_id": ctx.account_id,
                "symbol": ctx.symbol,
                "timeframe": ctx.timeframe,
                "bar_time": ctx.bar_time,
                "status": status,
                "plan_id": plan_id,
                "reasoning": str(pi_trace.get("reasoning") or ""),
                "tool_calls": merged_tools,
                "skills_used": list(ctx.loaded_skills),
                "usage": dict(pi_usage or {}),
                "duration_ms": duration_ms,
                "error_text": error_text,
            }
        )

    def _emit_agent_event(
        self,
        *,
        account_id: str,
        event_type: str,
        payload: dict[str, Any],
    ) -> None:
        if self._events is None:
            return
        pub = getattr(self._events, "publish", None)
        if callable(pub):
            try:
                pub(
                    {
                        "event_id": f"evt_{event_type}_{int(time.time() * 1000)}",
                        "event_type": event_type,
                        "account_id": account_id,
                        "source": "dual_layer_agent",
                        "timestamp": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "payload": payload,
                    }
                )
            except Exception:
                pass

    def _schedule_bg(self, coro: Awaitable[Any]) -> None:
        async def _runner() -> None:
            await coro

        task = asyncio.create_task(_runner())
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    def _notify_failure(self, account_id: str, symbol: str, timeframe: str, err: Exception) -> None:
        if self._feishu is None:
            return
        send_fn = getattr(self._feishu, "send", None)
        if not callable(send_fn):
            return
        msg = f"[战略层异常告警] {account_id} {symbol} ({timeframe}) 复盘失败，已恢复旧有效剧本: {err}"

        async def _emit() -> None:
            try:
                res = send_fn({"title": "战略层复盘告警", "content": msg})
                if hasattr(res, "__await__"):
                    await res
            except Exception:
                _logger.warning("feishu alert failed", exc_info=True)

        try:
            self._schedule_bg(_emit())
        except RuntimeError:
            pass
