"""巡检层六步流水线（Spec §7）。

PatrolPipeline.run() 顺序执行：
  步骤1  读单活剧本（refreshing 屏障在完成步骤2硬失效检查后触发 pause_new_entry）
  步骤2  硬失效熔断（收盘破 invalidation_price → 仅撤挂单，不平持仓，不触发盘中紧急复盘）
  步骤3  四重防重与保本 + 入场区不重叠加仓门禁
  步骤4  严格近区预筛（0 token 直接退出）
  步骤5  AI 战术决策（schema 中无点位止损/止盈参数）
  步骤6  SL/TP 锁死 + 区间钳制 + 有效期注入 + 实时双 R:R + 分布式锁原子 CAS 下发
"""

from __future__ import annotations

import inspect
import json
import logging
import os
import time
from typing import Any

from backend.persistence.store import EaStore
from backend.services.patrol.reconcile import parse_split_tickets
from backend.services.strategy.htf_cache import load_bars_ascending
from backend.services.strategy.plan_cache import StrategyPlanStateManager

__all__ = ["PATROL_ACTION_SCHEMA", "PatrolPipeline"]

_logger = logging.getLogger("goldbot.patrol")

# 步骤 5 AI 输出 schema：完全剥夺风控止损与止盈字段（Spec §7 步骤5）
PATROL_ACTION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "action": {
            "type": "string",
            "enum": ["HOLD", "MARKET_ORDER", "PENDING_ORDER", "CANCEL_PENDING"],
        },
        "direction": {"type": "string", "enum": ["BUY", "SELL"]},
        "order_type": {
            "type": "string",
            "enum": ["MARKET", "BUY_LIMIT", "SELL_LIMIT", "BUY_STOP", "SELL_STOP"],
        },
        "entry_price": {"type": "number"},
        "ticket": {"type": "integer"},
        "reason": {"type": "string"},
    },
    "required": ["action"],
}

_ZONE_BUFFER_DEFAULT = 20.0
_TP1_MIN_RR = 1.0
_TP2_MIN_RR = 1.5


def _env_bool(name: str, default: bool, *, fallback_name: str | None = None) -> bool:
    raw = os.environ.get(name)
    if raw is None and fallback_name is not None:
        raw = os.environ.get(fallback_name)
    if raw is None:
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off")


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        val = float(raw)
        return val if val >= 0 else default
    except ValueError:
        return default


def _is_ai_position(position: dict[str, Any]) -> bool:
    source = str(position.get("source", "")).strip().lower()
    strategy = str(position.get("strategy", "")).strip().lower()
    comment = str(position.get("comment", "")).strip().lower()
    return source == "ai" or strategy == "ai_signal" or comment.startswith("gb_ai_signal")


def _is_pending_position(position: dict[str, Any]) -> bool:
    order_class = str(position.get("order_class", "")).strip().lower()
    if order_class:
        return order_class == "pending"
    pos_type = str(position.get("type", "")).strip().upper()
    return "LIMIT" in pos_type or "STOP" in pos_type


def _decode_json_list(raw: Any) -> list[Any]:
    if isinstance(raw, list):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, list) else []
        except (TypeError, ValueError):
            return []
    return []


def _decode_json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except (TypeError, ValueError):
            return {}
    return {}


class PatrolPipeline:
    """巡检层六步流水线（Spec §7）。"""

    def __init__(
        self,
        store: EaStore,
        ai_client: Any = None,
        *,
        state_manager: StrategyPlanStateManager | None = None,
        zone_buffer: float | None = None,
        cooldown_seconds: int = 0,
        enqueue_commands: bool = False,
    ) -> None:
        self._store = store
        self._ai = ai_client
        self._state_manager = state_manager or StrategyPlanStateManager(store)
        self._zone_buffer = zone_buffer
        self._cooldown_seconds = max(0, int(cooldown_seconds))
        self._enqueue_commands = enqueue_commands
        self._last_dispatch_ts: dict[tuple[str, str, str], float] = {}
        self.on_command: Any = None

    async def run(
        self,
        account_id: str,
        symbol: str,
        bar_time: str,
        current_price: float,
        closed_bar_close: float,
        positions: list[dict[str, Any]] | None = None,
        pending_tickets: list[int] | None = None,
        *,
        timeframe: str = "M15",
        recent_bars: list[dict[str, Any]] | None = None,
        spread: float = 0.0,
        ea_symbol: str | None = None,
        skip_bar_claim: bool = False,
    ) -> dict[str, Any]:
        positions = positions or []
        pending_tickets = pending_tickets or []
        sym_upper = symbol.strip().upper()
        acct_upper = account_id.strip().upper()

        # ── 步骤 1：读单活剧本（先检查刷新屏障态） ────────────────────────────
        refreshing = await self._state_manager.is_refreshing(account_id, sym_upper)
        plan = (
            await self._state_manager.get_current_plan_for_invalidation(account_id, sym_upper)
            if refreshing
            else await self._state_manager.get_active_plan(account_id, sym_upper)
        )
        if plan is None:
            return {"action": "pause_new_entry"} if refreshing else {"action": "no_plan"}

        plan_id = str(plan["plan_id"])
        plan_payload = _decode_json_dict(plan.get("plan_payload_json"))
        target_symbol = ea_symbol or str(plan_payload.get("ea_symbol") or symbol)

        # 拆解实时持仓与挂单
        open_ai_positions: list[dict[str, Any]] = []
        open_market_tickets: set[int] = set()
        live_ai_pending_tickets: set[int] = {int(t) for t in pending_tickets if int(t) > 0}
        for pos in positions:
            ticket = int(pos.get("ticket", 0) or 0)
            if _is_pending_position(pos):
                if _is_ai_position(pos) and ticket > 0:
                    live_ai_pending_tickets.add(ticket)
            else:
                if ticket > 0:
                    open_market_tickets.add(ticket)
                if _is_ai_position(pos):
                    open_ai_positions.append(pos)

        # ── 步骤 2：硬失效熔断（即使在 refreshing 窗口也优先执行撤单，不阻塞） ───
        inv_price = float(plan.get("invalidation_price") or 0)
        bias = str(plan.get("bias", "hold")).strip().lower()
        invalidated = False
        if bias == "buy" and inv_price > 0 and closed_bar_close <= inv_price:
            invalidated = True
        elif bias == "sell" and inv_price > 0 and closed_bar_close >= inv_price:
            invalidated = True

        if invalidated:
            await self._state_manager.invalidate_plan(account_id, sym_upper, plan_id)
            cancel_set = set(live_ai_pending_tickets)
            for raw_t in _decode_json_list(plan.get("active_tickets")):
                try:
                    tid = int(raw_t)
                except (TypeError, ValueError):
                    continue
                if tid > 0 and tid not in open_market_tickets:
                    cancel_set.add(tid)
            tickets_to_cancel = sorted(cancel_set)
            for tid in tickets_to_cancel:
                await self._dispatch_command(
                    account_id,
                    {
                        "command_id": f"cancel_inv_{plan_id}_{tid}",
                        "action": "CANCEL_PENDING",
                        "symbol": target_symbol,
                        "ticket": tid,
                        "strategy": "ai_signal",
                        "plan_id": plan_id,
                        "cancel_origin": "hard_invalidation",
                        "reason": "hard_invalidation_price_breached",
                    },
                )
            await self._store.save_strategy_memory_log(
                {
                    "account_id": acct_upper,
                    "symbol": sym_upper,
                    "plan_id": plan_id,
                    "event_type": "invalidation",
                    "summary": (
                        f"硬失效熔断: {bias.upper()} 剧本收盘价 {closed_bar_close} "
                        f"{'<=' if bias == 'buy' else '>='} 失效位 {inv_price}，"
                        f"撤销 {len(tickets_to_cancel)} 个挂单"
                    ),
                }
            )
            return {
                "action": "invalidated",
                "cancelled_tickets": tickets_to_cancel,
                "closed_positions": [],
                "triggered_strategic_review": False,
            }

        if refreshing:
            return {"action": "pause_new_entry"}
        if bias == "hold":
            return {"action": "HOLD", "reason": "plan_hold"}

        # ── 步骤 3：四重防重与保本 + 区间不重叠加仓门禁 ───────────────────────────
        if not skip_bar_claim:
            claimed = await self._store.claim_bar_close_event(account_id, sym_upper, "patrol", bar_time)
            if not claimed:
                return {"action": "skipped_idempotent"}

        if self._cooldown_seconds > 0:
            last_ts = self._last_dispatch_ts.get((acct_upper, sym_upper, bias))
            if last_ts is not None and (time.monotonic() - last_ts) < self._cooldown_seconds:
                return {"action": "skipped_cooldown"}

        orders_placed = int(plan.get("orders_placed", 0) or 0)
        max_orders = int(plan.get("max_orders", 1) or 1)
        if orders_placed >= max_orders:
            return {"action": "quota_exhausted"}

        # 检查同品种队列中是否存在在途开仓指令（queued / delivered）
        for cmd in await self._store.list_commands(account_id):
            cmd_status = str(cmd.get("status", "")).strip().lower()
            cmd_sym = str(cmd.get("symbol", "")).strip().upper()
            cmd_action = str(cmd.get("action", "")).strip().upper()
            if (
                cmd_status in ("queued", "delivered")
                and cmd_action == "SIGNAL"
                and (not cmd_sym or cmd_sym in (sym_upper, target_symbol.strip().upper()))
            ):
                return {"action": "blocked_inflight_command"}

        # 存活 AI 持仓：任一未推保本 OR 持仓开仓价落入新剧本入场区 → 阻断加仓
        zone_low = float(plan.get("entry_zone_low") or 0)
        zone_high = float(plan.get("entry_zone_high") or 0)
        for pos in open_ai_positions:
            pos_type = str(pos.get("type", "BUY")).strip().upper()
            pos_sl = float(pos.get("sl", 0) or 0)
            pos_open = float(pos.get("open_price", 0) or 0)
            is_be = (pos_sl >= pos_open > 0) if "BUY" in pos_type else (0 < pos_sl <= pos_open)
            if not is_be:
                return {"action": "blocked_unprotected_position"}
            if zone_low > 0 and zone_high > 0 and zone_low <= pos_open <= zone_high:
                return {"action": "blocked_overlapping_zone"}

        # ── 步骤 4：严格近区预筛（0 token 直接退出） ─────────────────────────────
        prefilter_enabled = _env_bool(
            "GB_PATROL_PREFILTER_ENABLED", True, fallback_name="GB_M5_PREFILTER_ENABLED"
        )
        buf = (
            float(self._zone_buffer)
            if self._zone_buffer is not None
            else _env_float("GB_PATROL_ZONE_BUFFER", _ZONE_BUFFER_DEFAULT)
        )
        if prefilter_enabled and (current_price < zone_low - buf or current_price > zone_high + buf):
            return {"action": "out_of_zone"}

        # ── 步骤 5：AI 战术决策 ───────────────────────────────────────────────
        ai_result = await self._call_ai(
            plan=plan,
            timeframe=timeframe,
            current_price=current_price,
            spread=spread,
            positions=positions,
            pending_tickets=sorted(live_ai_pending_tickets),
            recent_bars=recent_bars or [],
        )
        ai_action = str(ai_result.get("action", "HOLD")).strip().upper()
        ai_direction = str(ai_result.get("direction") or bias).strip().upper()
        entry_price_raw = ai_result.get("entry_price")

        if ai_action == "HOLD":
            return {"action": "HOLD"}

        if ai_action == "CANCEL_PENDING":
            req_ticket = int(ai_result.get("ticket") or 0)
            plan_pending = [
                int(t)
                for t in _decode_json_list(plan.get("active_tickets"))
                if int(t or 0) > 0 and int(t) not in open_market_tickets
            ]
            cancel_targets = (
                [req_ticket]
                if req_ticket > 0
                else sorted(set(live_ai_pending_tickets) | set(plan_pending))
            )
            if not cancel_targets:
                return {"action": "HOLD", "reason": "no_pending_to_cancel"}
            for tid in cancel_targets:
                await self._dispatch_command(
                    account_id,
                    {
                        "command_id": f"cancel_tactical_{plan_id}_{tid}",
                        "action": "CANCEL_PENDING",
                        "symbol": target_symbol,
                        "ticket": tid,
                        "strategy": "ai_signal",
                        "plan_id": plan_id,
                        "cancel_origin": "patrol_tactical",
                        "reason": str(ai_result.get("reason") or "tactical_cancel"),
                    },
                )
            return {"action": "CANCEL_PENDING", "cancelled_tickets": cancel_targets}

        if ai_action not in ("MARKET_ORDER", "PENDING_ORDER"):
            return {"action": ai_action}

        if live_ai_pending_tickets:
            return {"action": "blocked_existing_pending"}

        # ── 步骤 6：SL/TP 锁死 + 入场钳制 + 实时 R:R + 分布式锁原子 CAS ─────────
        if ai_direction != bias.upper():
            return {"action": "direction_mismatch", "reason": f"AI direction {ai_direction} != {bias}"}

        allowed_types = [
            str(item).strip().upper()
            for item in _decode_json_list(plan.get("allowed_order_types"))
            if str(item).strip()
        ]
        if not allowed_types:
            allowed_types = (
                ["MARKET", "BUY_LIMIT", "BUY_STOP"]
                if bias == "buy"
                else ["MARKET", "SELL_LIMIT", "SELL_STOP"]
            )

        if ai_action == "MARKET_ORDER":
            if "MARKET" not in allowed_types:
                return {"action": "order_type_not_allowed", "order_type": "MARKET"}
            cmd_order_type = "market"
            entry_ref = current_price
        else:
            default_pending = "BUY_LIMIT" if bias == "buy" else "SELL_LIMIT"
            cmd_order_type = str(ai_result.get("order_type") or default_pending).strip().upper()
            if cmd_order_type not in allowed_types or cmd_order_type not in (
                "BUY_LIMIT",
                "SELL_LIMIT",
                "BUY_STOP",
                "SELL_STOP",
            ):
                return {"action": "order_type_not_allowed", "order_type": cmd_order_type}
            raw_entry = (
                (zone_low + zone_high) / 2.0
                if entry_price_raw is None
                else float(entry_price_raw)
            )
            entry_ref = (
                min(max(raw_entry, zone_low), zone_high)
                if (zone_low > 0 and zone_high >= zone_low)
                else raw_entry
            )
            geom_err = self._check_pending_geometry(cmd_order_type, entry_ref, current_price)
            if geom_err:
                return {"action": "order_price_invalid", "reason": geom_err}

        sl = float(plan.get("stop_loss") or 0)
        tp1 = float(plan.get("take_profit_1") or 0)
        tp2 = float(plan.get("take_profit_2") or 0)
        rr_err = self._check_rr(bias, entry_ref, sl, tp1, tp2)
        if rr_err:
            return {"action": "rr_rejected", "reason": rr_err}

        async with self._state_manager.acquire_plan_lock(plan_id) as locked:
            if not locked:
                return {"action": "locked"}
            updated_plan = await self._state_manager.cas_increment_orders_placed(plan_id)
            if updated_plan is None:
                return {"action": "quota_exhausted"}

            seq = int(updated_plan.get("orders_placed", 1) or 1)
            order_cmd: dict[str, Any] = {
                "command_id": f"patrol_{plan_id}_{seq}",
                "action": "SIGNAL",
                "order_type": cmd_order_type,
                "type": bias.upper(),
                "symbol": target_symbol,
                "sl": sl,
                "tp": tp2,
                "tp1": tp1,
                "tp2": tp2,
                "tp_split": True,
                "lots": 0,
                "strategy": "ai_signal",
                "account_id": account_id,
                "plan_id": plan_id,
            }
            if ai_action == "PENDING_ORDER":
                order_cmd["entry"] = entry_ref
                order_cmd["expiration"] = int(plan.get("expires_at") or 0)

            await self._dispatch_command(account_id, order_cmd)

        self._last_dispatch_ts[(acct_upper, sym_upper, bias)] = time.monotonic()
        await self._store.save_strategy_memory_log(
            {
                "account_id": acct_upper,
                "symbol": sym_upper,
                "plan_id": plan_id,
                "event_type": "patrol_entry",
                "summary": (
                    f"{timeframe} 巡检触发 {cmd_order_type} {bias.upper()} "
                    f"entry={entry_ref:.2f} SL={sl:.2f} TP1={tp1:.2f} TP2={tp2:.2f}"
                ),
            }
        )
        return {"action": ai_action, "command": order_cmd}

    async def run_from_store(
        self,
        account_id: str,
        symbol: str,
        timeframe: str,
        bar_time: str,
        *,
        skip_bar_claim: bool = False,
    ) -> dict[str, Any]:
        """从 store 加载最新行情/持仓/K线并执行 PatrolPipeline.run。"""
        sym_upper = symbol.strip().upper()
        tf_upper = timeframe.strip().upper()
        tick = (await self._store.get_latest_tick(account_id, sym_upper)) or {}
        bid = float(tick.get("bid", 0) or 0)
        ask = float(tick.get("ask", 0) or 0)
        spread = float(tick.get("spread", 0) or 0)
        bars = await load_bars_ascending(self._store, account_id, sym_upper, tf_upper, limit=20)
        # 优先取时间对齐的已收线 K 线，否则退化取倒数第二根（或最后一根）
        closed_bar: dict[str, Any] = {}
        for bar in reversed(bars):
            if str(bar.get("time", bar.get("bar_time", ""))) == str(bar_time):
                closed_bar = bar
                break
        if not closed_bar and bars:
            closed_bar = bars[-2] if len(bars) >= 2 else bars[-1]
        closed_close = float(closed_bar.get("close", 0) or 0)
        if bid > 0 and ask > 0:
            current_price = (bid + ask) / 2.0
        else:
            current_price = bid or ask or closed_close
        if closed_close <= 0:
            closed_close = current_price

        positions = await self._store.get_positions(account_id, sym_upper)
        ea_symbol = str(tick.get("symbol") or "").strip() or None
        pending_tickets = [
            int(p["ticket"])
            for p in positions
            if _is_ai_position(p) and _is_pending_position(p) and int(p.get("ticket", 0) or 0) > 0
        ]
        # 同时检查历史回报中已登记的拆单挂单（若 EA /positions 快照仅回报主单或滞后）
        active_plan = await self._state_manager.get_current_plan_for_invalidation(account_id, sym_upper)
        if active_plan is not None and not ea_symbol:
            payload = _decode_json_dict(active_plan.get("plan_payload_json"))
            ea_symbol = str(payload.get("ea_symbol") or "").strip() or None
        open_market_set = {
            int(p.get("ticket", 0) or 0)
            for p in positions
            if not _is_pending_position(p) and int(p.get("ticket", 0) or 0) > 0
        }
        plan_tickets = (
            {int(t) for t in _decode_json_list(active_plan.get("active_tickets")) if int(t or 0) > 0}
            if active_plan is not None
            else set()
        )
        for cmd in await self._store.get_order_results(account_id):
            if str(cmd.get("result", "")).upper() in ("OK", "PARTIAL"):
                for t in parse_split_tickets(cmd.get("ticket"), str(cmd.get("error", ""))):
                    if t not in pending_tickets and t in plan_tickets and t not in open_market_set:
                        pending_tickets.append(t)
        for stored_cmd in await self._store.list_commands(account_id):
            if str(stored_cmd.get("status", "")).lower() != "acked":
                continue
            err_text = str(stored_cmd.get("error_text", ""))
            if "split_pending" not in err_text:
                continue
            raw_t = stored_cmd.get("ticket")
            tid = int(raw_t) if isinstance(raw_t, (int, float)) else None
            for t in parse_split_tickets(tid, err_text):
                if t not in pending_tickets and t in plan_tickets and t not in open_market_set:
                    pending_tickets.append(t)

        return await self.run(
            account_id=account_id,
            symbol=sym_upper,
            bar_time=bar_time,
            current_price=current_price,
            closed_bar_close=closed_close,
            positions=positions,
            pending_tickets=pending_tickets,
            timeframe=tf_upper,
            recent_bars=bars[-12:],
            spread=spread,
            ea_symbol=ea_symbol,
            skip_bar_claim=skip_bar_claim,
        )

    async def _dispatch_command(self, account_id: str, cmd: dict[str, Any]) -> None:
        if self._enqueue_commands:
            await self._store.enqueue_command(account_id, cmd)
        if self.on_command is not None:
            outcome = self.on_command(cmd)
            if inspect.isawaitable(outcome):
                await outcome

    async def _call_ai(
        self,
        *,
        plan: dict[str, Any],
        timeframe: str,
        current_price: float,
        spread: float,
        positions: list[dict[str, Any]],
        pending_tickets: list[int],
        recent_bars: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """步骤 5：调用快模型做战术执行判断（schema 中无止损/止盈点位参数）。"""
        if self._ai is None:
            return {"action": "HOLD"}
        compact_bars = [
            {
                "time": b.get("time", b.get("bar_time")),
                "open": b.get("open"),
                "high": b.get("high"),
                "low": b.get("low"),
                "close": b.get("close"),
            }
            for b in recent_bars[-12:]
        ]
        context = {
            "timeframe": timeframe,
            "plan": {
                "bias": plan.get("bias"),
                "entry_zone_low": plan.get("entry_zone_low"),
                "entry_zone_high": plan.get("entry_zone_high"),
                "allowed_order_types": _decode_json_list(plan.get("allowed_order_types")),
                "confidence": plan.get("confidence"),
            },
            "current_price": current_price,
            "spread": spread,
            "positions_count": len(positions),
            "pending_tickets": pending_tickets,
            "recent_bars": compact_bars,
        }
        system_prompt = (
            "你是黄金/大宗商品巡检层战术执行官。只能基于当前剧本方向、入场区和近期 K 线形态，"
            "决定 HOLD、MARKET_ORDER、PENDING_ORDER 或 CANCEL_PENDING。严禁自行计算或推测风控点位。"
        )
        opts = {
            "tools": [
                {
                    "name": "patrol_decision",
                    "description": "输出巡检战术决策（仅方向、挂单类型与入场价，不含风控点位）",
                    "parameters": PATROL_ACTION_SCHEMA,
                }
            ],
            "tool_choice": {"type": "function", "function": {"name": "patrol_decision"}},
            "temperature": 0.1,
        }
        try:
            if hasattr(self._ai, "stream_layered"):
                stream_res = await self._ai.stream_layered(
                    [system_prompt], [json.dumps(context, ensure_ascii=False)], opts
                )
                tool_use = getattr(stream_res, "tool_use", None)
                if tool_use is not None and isinstance(getattr(tool_use, "input", None), dict):
                    return dict(tool_use.input)
                if isinstance(stream_res, dict):
                    raw_tool = stream_res.get("toolUse")
                    if isinstance(raw_tool, dict) and isinstance(raw_tool.get("input"), dict):
                        return dict(raw_tool["input"])
                    content = str(stream_res.get("content") or "")
                    if content.strip():
                        parsed = json.loads(content)
                        if isinstance(parsed, dict):
                            return parsed
                return {"action": "HOLD"}

            raw = await self._ai.invoke_layered(
                [system_prompt], [json.dumps(context, ensure_ascii=False)], opts
            )
            result = json.loads(raw) if isinstance(raw, str) else raw
            return result if isinstance(result, dict) else {"action": "HOLD"}
        except Exception:
            _logger.exception("patrol AI call failed")
            return {"action": "HOLD"}

    @staticmethod
    def _check_pending_geometry(order_type: str, entry: float, current_price: float) -> str | None:
        if current_price <= 0:
            return None
        if order_type == "BUY_LIMIT" and not (entry < current_price):
            return f"BUY_LIMIT 入场价 {entry} 必须 < 现价 {current_price}"
        if order_type == "BUY_STOP" and not (entry > current_price):
            return f"BUY_STOP 突破入场价 {entry} 必须 > 现价 {current_price}"
        if order_type == "SELL_LIMIT" and not (entry > current_price):
            return f"SELL_LIMIT 入场价 {entry} 必须 > 现价 {current_price}"
        if order_type == "SELL_STOP" and not (entry < current_price):
            return f"SELL_STOP 突破入场价 {entry} 必须 < 现价 {current_price}"
        return None

    @staticmethod
    def _check_rr(
        bias: str,
        entry: float,
        sl: float,
        tp1: float,
        tp2: float,
    ) -> str | None:
        """实时 R:R 验算（Spec §7 步骤 6③）：TP1 >= 1.0R，TP2 >= 1.5R。"""
        if bias == "buy":
            risk = entry - sl
            if risk <= 0:
                return f"BUY 风险 <= 0 (entry={entry}, SL={sl})"
            rr1 = (tp1 - entry) / risk
            rr2 = (tp2 - entry) / risk
        else:
            risk = sl - entry
            if risk <= 0:
                return f"SELL 风险 <= 0 (entry={entry}, SL={sl})"
            rr1 = (entry - tp1) / risk
            rr2 = (entry - tp2) / risk

        if rr1 < _TP1_MIN_RR:
            return f"实时 R:R TP1={rr1:.3f} < {_TP1_MIN_RR}（entry={entry}, SL={sl}, TP1={tp1}）"
        if rr2 < _TP2_MIN_RR:
            return f"实时 R:R TP2={rr2:.3f} < {_TP2_MIN_RR}（entry={entry}, SL={sl}, TP2={tp2}）"
        return None
