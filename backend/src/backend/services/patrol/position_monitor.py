"""双层 AI 架构在途持仓全生命周期自动风控器（Phase 2.1 — 全自动果断风控策略）。

接管 `dual_layer` 模式下所有 `ai_signal` 在途订单与挂单的盘中/收线生命周期：
1. 仅当持仓自身归属的原剧本 TP1 达到时（自身拆单 A 腿在原剧本 TP1 盈利出局，或实时盘口触达
   原剧本 `take_profit_1`）→ 自动将剩余 B 腿/在途仓位止损推至保本价（MODIFY），
   同时解锁巡检层 Step 3 的 `blocked_unprotected_position`；严禁跨剧本兜底或按 1R 提前推保本；
2. 巡检层收盘跌破/涨破 `invalidation_price` → 自动对归属该失效剧本的在途 `ai_signal` 市价单下发 `CLOSE` 平仓；
3. 战略层新剧本明确反手（`buy` <-> `sell`，不含 `hold`） → 自动平掉反向旧 `ai_signal` 市价单，打破多空死锁；
4. 盘中极端闪崩穿透 `invalidation_price`（超出 0.35 * H1 ATR） → 提前熔断撤掉危险未成交挂单（CANCEL_PENDING）。
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any

from backend.agents.config.symbol_profile import canonicalize_broker_symbol, get_symbol_profile
from backend.persistence.records import EaRecord
from backend.persistence.store import EaStore
from backend.persistence.strategy_support import decode_ticket_list, parse_split_leg_tickets
from backend.services.strategy.htf_cache import load_bars_ascending
from backend.services.strategy.plan_cache import StrategyPlanStateManager
from backend.trading_core.indicators.index import atr as _atr

__all__ = ["DualLayerPositionMonitor"]

_ACTION_COOLDOWN_SEC = 300.0  # 同一 ticket 5 分钟冷却，防 EA 5 秒轮询重复下发
_NEGATIVE_CACHE_TTL_SEC = 30.0  # 无法归属的孤儿/手工单负缓存 TTL，避免每 5s 反复全表查库
_MAX_TICKET_CACHE_ENTRIES = 2048
_STOPLEVEL_MIN_POINTS = 5     # 距当前盘口至少保留 5 微点安全缓冲，避免 MT4/MT5 Error 130


@dataclass(frozen=True)
class _TicketOrigin:
    plan: EaRecord
    leg_a_ticket: int | None
    leg_b_ticket: int | None
    split_tickets: tuple[int, ...]
    from_signal_cmd: bool


def _is_pending(pos: EaRecord) -> bool:
    cls = str(pos.get("order_class") or pos.get("orderClass") or "").strip().lower()
    if cls == "pending":
        return True
    if cls == "market":
        return False
    ptype = str(pos.get("type") or "").strip().upper()
    return ptype not in ("BUY", "SELL")


def _is_ai_position(pos: EaRecord) -> bool:
    strategy = str(pos.get("strategy") or "").strip().lower()
    if strategy == "ai_signal":
        return True
    comment = str(pos.get("comment") or "").strip()
    if comment.startswith("GB_ai_signal"):
        return True
    try:
        magic = int(pos.get("magic") or 0)
    except (TypeError, ValueError):
        magic = 0
    return magic == 20250238


def _same_instrument(sym_a: str, sym_b: str) -> bool:
    a = sym_a.strip().upper()
    b = sym_b.strip().upper()
    if not a or not b:
        return True
    if a == b:
        return True
    return canonicalize_broker_symbol(a) == canonicalize_broker_symbol(b)


def _is_at_or_better_than_breakeven(side: str, open_price: float, sl: float) -> bool:
    if open_price <= 0 or sl <= 0:
        return False
    eps = max(open_price * 1e-6, 1e-6)
    if side == "BUY":
        return sl >= open_price - eps
    if side == "SELL":
        return sl <= open_price + eps
    return False


class DualLayerPositionMonitor:
    """双层架构专属在途持仓监控与果断风控执行器。"""

    def __init__(
        self,
        store: EaStore,
        state_manager: StrategyPlanStateManager,
        *,
        cooldown_seconds: float = _ACTION_COOLDOWN_SEC,
        negative_cache_ttl_seconds: float = _NEGATIVE_CACHE_TTL_SEC,
    ) -> None:
        self._store = store
        self._state_manager = state_manager
        self._cooldown_seconds = cooldown_seconds
        self._negative_cache_ttl = max(0.0, float(negative_cache_ttl_seconds))
        self._cooldown_until: dict[tuple[str, int, str], float] = {}
        self._ticket_origin_cache: dict[tuple[str, int], _TicketOrigin] = {}
        self._ticket_unresolved_until: dict[tuple[str, int], float] = {}
        self._account_locks: dict[str, asyncio.Lock] = {}

    def invalidate_ticket_cache(
        self, account_id: str, tickets: list[int] | set[int] | None = None
    ) -> None:
        """清除指定账户（或指定 ticket）的原剧本归属缓存（例如新订单回报落地后）。"""
        account_upper = account_id.strip().upper()
        if tickets is not None:
            for raw_t in tickets:
                if isinstance(raw_t, bool):
                    continue
                try:
                    tid = int(raw_t)
                except (TypeError, ValueError):
                    continue
                if tid > 0:
                    key = (account_upper, tid)
                    self._ticket_origin_cache.pop(key, None)
                    self._ticket_unresolved_until.pop(key, None)
            return
        for cache in (self._ticket_origin_cache, self._ticket_unresolved_until):
            for key in [k for k in cache if k[0] == account_upper]:
                cache.pop(key, None)

    def _lock_for(self, account_id: str) -> asyncio.Lock:
        key = account_id.strip().upper()
        lk = self._account_locks.get(key)
        if lk is None:
            lk = asyncio.Lock()
            self._account_locks[key] = lk
        return lk

    def _in_cooldown(self, account_id: str, ticket: int, action: str, now_mono: float) -> bool:
        until = self._cooldown_until.get((account_id.strip().upper(), ticket, action.upper()))
        return until is not None and now_mono < until

    def _mark_cooldown(self, account_id: str, ticket: int, action: str, now_mono: float) -> None:
        self._cooldown_until[(account_id.strip().upper(), ticket, action.upper())] = (
            now_mono + self._cooldown_seconds
        )

    async def _safe_enqueue(
        self,
        account_id: str,
        ticket: int,
        action: str,
        cmd: EaRecord,
        now_mono: float,
    ) -> bool:
        self._mark_cooldown(account_id, ticket, action, now_mono)
        if await self._store.get_command(str(cmd["command_id"])) is not None:
            return False
        await self._store.enqueue_command(account_id, cmd)
        return True

    async def on_positions_updated(self, account_id: str, symbol: str) -> list[EaRecord]:
        """响应 EA `/positions` 快照：执行 TP1 后自动推保本 + 盘中闪崩破失效位撤挂单保护。"""
        async with self._lock_for(account_id):
            return await self._on_positions_updated_locked(account_id, symbol)

    async def _on_positions_updated_locked(self, account_id: str, symbol: str) -> list[EaRecord]:
        sym_upper = symbol.strip().upper()
        positions = await self._store.get_positions(account_id, sym_upper)
        if not positions:
            return []

        ai_market: list[EaRecord] = []
        ai_pending: list[EaRecord] = []
        for pos in positions:
            if not _is_ai_position(pos) or not _same_instrument(str(pos.get("symbol") or sym_upper), sym_upper):
                continue
            ticket = int(pos.get("ticket", 0) or 0)
            if ticket <= 0:
                continue
            if _is_pending(pos):
                ai_pending.append(pos)
            else:
                ai_market.append(pos)

        if not ai_market and not ai_pending:
            return []

        now_mono = time.monotonic()
        now_epoch = int(time.time())

        unprotected_market: list[tuple[EaRecord, int, str, float, float, float]] = []
        for pos in ai_market:
            tid = int(pos["ticket"])
            side = str(pos.get("type") or "").strip().upper()
            open_price = float(pos.get("open_price") or pos.get("openPrice") or 0)
            old_sl = float(pos.get("sl") or 0)
            tp_val = float(pos.get("tp") or 0)
            if side not in ("BUY", "SELL") or open_price <= 0:
                continue
            if _is_at_or_better_than_breakeven(side, open_price, old_sl):
                continue
            if self._in_cooldown(account_id, tid, "MODIFY", now_mono):
                continue
            unprotected_market.append((pos, tid, side, open_price, old_sl, tp_val))

        if not ai_pending and not unprotected_market:
            return []

        tick = (await self._store.get_latest_tick(account_id, sym_upper)) or {}
        bid = float(tick.get("bid", 0) or 0)
        ask = float(tick.get("ask", 0) or 0)
        active_plan = await self._state_manager.get_active_plan(account_id, sym_upper)
        closed_trades = (
            await self._store.list_closed_trades(account_id, limit=50)
            if unprotected_market
            else []
        )

        emitted: list[EaRecord] = []

        # ── 1) 盘中极端闪崩破 invalidation_price 提前撤危险未成交挂单 ──
        if active_plan is not None and ai_pending and (bid > 0 or ask > 0):
            inv_price = float(active_plan.get("invalidation_price") or 0)
            bias = str(active_plan.get("bias") or "").strip().lower()
            if inv_price > 0 and bias in ("buy", "sell"):
                h1_bars = await load_bars_ascending(self._store, account_id, sym_upper, "H1", limit=25)
                h1_atr = self._compute_atr(h1_bars)
                buffer = h1_atr * 0.35 if h1_atr > 0 else inv_price * 0.0015
                ref_price = bid if bias == "buy" and bid > 0 else (ask if ask > 0 else bid)
                breached = (bias == "buy" and ref_price <= inv_price - buffer) or (
                    bias == "sell" and ref_price >= inv_price + buffer
                )
                if breached:
                    for pend in ai_pending:
                        tid = int(pend["ticket"])
                        if self._in_cooldown(account_id, tid, "CANCEL_PENDING", now_mono):
                            continue
                        ea_sym = str(pend.get("symbol") or sym_upper)
                        cmd = {
                            "command_id": f"dlpm_cb_cancel_{account_id}_{tid}_{now_epoch}",
                            "action": "CANCEL_PENDING",
                            "source": "position_manager",
                            "strategy": "ai_signal",
                            "symbol": ea_sym,
                            "ticket": tid,
                            "reason": "intrabar_invalidation_circuit_breaker",
                        }
                        if await self._safe_enqueue(account_id, tid, "CANCEL_PENDING", cmd, now_mono):
                            emitted.append(cmd)

        # ── 2) 仅当原剧本 TP1 达成（同单/同剧本 A 腿 TP1 止盈或现价触达原剧本 TP1）→ 推保本 ──
        for pos, tid, side, open_price, old_sl, tp_val in unprotected_market:
            origin = await self._resolve_ticket_origin(
                account_id=account_id,
                sym_upper=sym_upper,
                tid=tid,
                active_plan=active_plan,
                now_mono=now_mono,
            )
            if origin is None:
                continue
            should_be, reason = self._should_move_to_breakeven(
                pos=pos,
                side=side,
                open_price=open_price,
                bid=bid,
                ask=ask,
                origin=origin,
                open_ai_market=ai_market,
                ai_pending=ai_pending,
                closed_trades=closed_trades,
            )
            if not should_be:
                continue

            ea_sym = str(pos.get("symbol") or sym_upper)
            be_sl = self._compute_safe_breakeven_sl(
                symbol=ea_sym,
                side=side,
                open_price=open_price,
                bid=bid,
                ask=ask,
            )
            if be_sl is None:
                continue

            cmd = {
                "command_id": f"dlpm_be_{account_id}_{tid}_{now_epoch}",
                "action": "MODIFY",
                "source": "position_manager",
                "strategy": "ai_signal",
                "symbol": ea_sym,
                "ticket": tid,
                "sl": be_sl,
                "new_sl": be_sl,
                "old_sl": old_sl,
                "tp": tp_val,
                "reason": reason,
            }
            if not await self._safe_enqueue(account_id, tid, "MODIFY", cmd, now_mono):
                continue
            emitted.append(cmd)
            owner_plan = origin.plan
            await self._store.save_patrol_log(
                {
                    "account_id": account_id,
                    "symbol": sym_upper,
                    "trigger_type": "position_lifecycle",
                    "tier": "position_mgr",
                    "alert_level": "info",
                    "action_taken": "AUTO_BREAKEVEN",
                    "summary": f"持仓 #{tid} ({side}) 自动推保本 SL {old_sl} -> {be_sl} ({reason})",
                    "details": {
                        "ticket": tid,
                        "plan_id": owner_plan.get("plan_id"),
                        "take_profit_1": owner_plan.get("take_profit_1"),
                        "old_sl": old_sl,
                        "new_sl": be_sl,
                        "reason": reason,
                    },
                }
            )

        return emitted

    async def close_invalidated_plan_positions(
        self,
        *,
        account_id: str,
        symbol: str,
        plan: EaRecord,
        open_ai_positions: list[EaRecord],
        ea_symbol: str,
    ) -> list[int]:
        """当剧本收盘确认破 `invalidation_price` 时，自动平掉归属该剧本方向的在途 AI 市价单。"""
        plan_bias = str(plan.get("bias") or "").strip().lower()
        target_side = "BUY" if plan_bias == "buy" else ("SELL" if plan_bias == "sell" else "")
        if not target_side or not open_ai_positions:
            return []

        plan_tickets = set(decode_ticket_list(plan.get("active_tickets")))
        closed_tickets: list[int] = []
        now_mono = time.monotonic()
        now_epoch = int(time.time())

        for pos in open_ai_positions:
            tid = int(pos.get("ticket", 0) or 0)
            side = str(pos.get("type") or "").strip().upper()
            if tid <= 0 or side != target_side:
                continue
            # 若剧本登记了 active_tickets 且非空，优先匹配同剧本或同品种同向未保本风险单
            open_p = float(pos.get("open_price") or pos.get("openPrice") or 0)
            sl_p = float(pos.get("sl") or 0)
            if plan_tickets and tid not in plan_tickets and _is_at_or_better_than_breakeven(side, open_p, sl_p):
                continue
            if self._in_cooldown(account_id, tid, "CLOSE", now_mono):
                continue

            pos_sym = str(pos.get("symbol") or ea_symbol or symbol)
            lots = float(pos.get("lots") or 0)
            cmd: EaRecord = {
                "command_id": f"dlpm_inv_close_{account_id}_{tid}_{now_epoch}",
                "action": "CLOSE",
                "source": "position_manager",
                "strategy": "ai_signal",
                "symbol": pos_sym,
                "ticket": tid,
                "reason": "hard_invalidation_exit",
            }
            if lots > 0:
                cmd["lots"] = lots
            if await self._safe_enqueue(account_id, tid, "CLOSE", cmd, now_mono):
                closed_tickets.append(tid)

        return closed_tickets

    async def close_reversed_ai_positions(
        self,
        *,
        account_id: str,
        symbol: str,
        new_bias: str,
        ea_symbol: str,
        open_positions: list[EaRecord],
    ) -> list[int]:
        """当战略层新剧本明确翻向（`buy` <-> `sell`，非 `hold`）时，自动平掉反向在途 AI 市价单。"""
        bias = new_bias.strip().lower()
        if bias not in ("buy", "sell"):
            return []
        opposite_side = "SELL" if bias == "buy" else "BUY"
        closed_tickets: list[int] = []
        now_mono = time.monotonic()
        now_epoch = int(time.time())

        for pos in open_positions:
            if not _is_ai_position(pos) or _is_pending(pos):
                continue
            if not _same_instrument(str(pos.get("symbol") or symbol), symbol):
                continue
            tid = int(pos.get("ticket", 0) or 0)
            side = str(pos.get("type") or str(pos.get("direction") or "")).strip().upper()
            if tid <= 0 or side != opposite_side:
                continue
            if self._in_cooldown(account_id, tid, "CLOSE", now_mono):
                continue

            pos_sym = str(pos.get("symbol") or ea_symbol or symbol)
            lots = float(pos.get("lots") or 0)
            cmd: EaRecord = {
                "command_id": f"dlpm_rev_close_{account_id}_{tid}_{now_epoch}",
                "action": "CLOSE",
                "source": "position_manager",
                "strategy": "ai_signal",
                "symbol": pos_sym,
                "ticket": tid,
                "reason": f"strategic_reversal_to_{bias}",
            }
            if lots > 0:
                cmd["lots"] = lots
            if await self._safe_enqueue(account_id, tid, "CLOSE", cmd, now_mono):
                closed_tickets.append(tid)

        return closed_tickets

    async def _resolve_ticket_origin(
        self,
        *,
        account_id: str,
        sym_upper: str,
        tid: int,
        active_plan: EaRecord | None,
        now_mono: float,
    ) -> _TicketOrigin | None:
        """精确追溯持仓所属原始剧本及拆单血缘；无法追溯时返回 None，绝不跨剧本兜底。"""
        key = (account_id.strip().upper(), tid)
        cached = self._ticket_origin_cache.get(key)
        if cached is not None:
            return cached

        in_active_plan = active_plan is not None and tid in decode_ticket_list(
            active_plan.get("active_tickets")
        )
        if not in_active_plan:
            neg_until = self._ticket_unresolved_until.get(key)
            if neg_until is not None and now_mono < neg_until:
                return None

        plan: EaRecord | None = None
        leg_a: int | None = None
        leg_b: int | None = None
        split_tickets: tuple[int, ...] = ()
        from_signal_cmd = False

        # 1) 优先从历史 SIGNAL 下单指令及其拆单回报（split / split_pending）反查原始 plan_id
        signal_cmd = await self._store.find_signal_command_by_ticket(account_id, tid)
        if signal_cmd is not None:
            raw_tid = signal_cmd.get("ticket")
            main_tid = (
                int(raw_tid)
                if isinstance(raw_tid, (int, float)) and not isinstance(raw_tid, bool)
                else None
            )
            leg_a, leg_b, cmd_tickets = parse_split_leg_tickets(
                main_tid, str(signal_cmd.get("error_text") or "")
            )
            cmd_plan_id = str(signal_cmd.get("plan_id") or "").strip()
            if cmd_plan_id:
                if (
                    active_plan is not None
                    and str(active_plan.get("plan_id") or "").strip() == cmd_plan_id
                ):
                    plan = active_plan
                else:
                    plan = await self._store.get_strategy_plan(cmd_plan_id)
            if plan is not None:
                split_tickets = tuple(cmd_tickets)
                from_signal_cmd = True
            else:
                leg_a = None
                leg_b = None

        # 2) 回退在 active_tickets 中全量精确查找（不受最近 5 份剧本窗口截断）
        if plan is None:
            if in_active_plan:
                plan = active_plan
            else:
                plan = await self._store.find_strategy_plan_by_ticket(account_id, tid)

        if plan is not None:
            plan_sym = str(plan.get("symbol") or "").strip()
            if plan_sym and not _same_instrument(plan_sym, sym_upper):
                plan = None

        if plan is None:
            if self._negative_cache_ttl > 0:
                if len(self._ticket_unresolved_until) >= _MAX_TICKET_CACHE_ENTRIES:
                    self._ticket_unresolved_until.pop(next(iter(self._ticket_unresolved_until)))
                self._ticket_unresolved_until[key] = now_mono + self._negative_cache_ttl
            return None

        if not split_tickets:
            split_tickets = tuple(decode_ticket_list(plan.get("active_tickets")))

        origin = _TicketOrigin(
            plan=plan,
            leg_a_ticket=leg_a,
            leg_b_ticket=leg_b,
            split_tickets=split_tickets,
            from_signal_cmd=from_signal_cmd,
        )
        self._ticket_unresolved_until.pop(key, None)
        if len(self._ticket_origin_cache) >= _MAX_TICKET_CACHE_ENTRIES:
            self._ticket_origin_cache.pop(next(iter(self._ticket_origin_cache)))
        self._ticket_origin_cache[key] = origin
        return origin

    @staticmethod
    def _closed_trade_reached_tp1(
        ct: EaRecord,
        *,
        side: str,
        open_price: float,
        tp1: float,
    ) -> bool:
        if tp1 <= 0 or float(ct.get("profit", 0) or 0) <= 0:
            return False
        ct_side = str(ct.get("side") or ct.get("type") or "").strip().upper()
        if ct_side and ct_side != side:
            return False
        close_price = float(ct.get("close_price", 0) or 0)
        if close_price <= 0:
            return False
        ref_open = float(ct.get("open_price", 0) or 0) or open_price
        base_tol = max(ref_open * 0.0005, 1e-5)
        tp1_dist = abs(tp1 - ref_open) if ref_open > 0 else 0.0
        tol = min(base_tol, tp1_dist * 0.1) if tp1_dist > 0 else base_tol
        if side == "BUY":
            return close_price >= tp1 - tol
        if side == "SELL":
            return close_price <= tp1 + tol
        return False

    @classmethod
    def _should_move_to_breakeven(
        cls,
        *,
        pos: EaRecord,
        side: str,
        open_price: float,
        bid: float,
        ask: float,
        origin: _TicketOrigin | None,
        open_ai_market: list[EaRecord],
        ai_pending: list[EaRecord],
        closed_trades: list[EaRecord],
    ) -> tuple[bool, str]:
        if origin is None:
            return False, ""
        owner_plan = origin.plan
        plan_bias = str(owner_plan.get("bias") or "").strip().lower()
        if (side == "BUY" and plan_bias != "buy") or (side == "SELL" and plan_bias != "sell"):
            return False, ""

        tp1 = float(owner_plan.get("take_profit_1") or 0)
        if tp1 <= 0:
            return False, ""

        tid = int(pos.get("ticket", 0) or 0)
        comment = str(pos.get("comment") or "").strip()
        plan_id = str(owner_plan.get("plan_id") or "").strip()
        live_ids = {
            int(p.get("ticket", 0) or 0)
            for p in (*open_ai_market, *ai_pending)
            if int(p.get("ticket", 0) or 0) > 0
        }

        # 条件 A：同一原剧本 / 同一拆单的兄弟 A 腿已在原剧本 TP1 止盈平仓
        if origin.leg_a_ticket is not None and origin.leg_b_ticket is not None:
            sibling_a_tickets = {origin.leg_a_ticket} if tid == origin.leg_b_ticket else set()
        elif not origin.from_signal_cmd and not comment.endswith("_A"):
            sibling_a_tickets = (
                set(decode_ticket_list(owner_plan.get("active_tickets"))) | set(origin.split_tickets)
            ) - {tid}
        else:
            sibling_a_tickets = set()

        if sibling_a_tickets and not (sibling_a_tickets & live_ids):
            for ct in closed_trades:
                ct_tid = int(ct.get("ticket", 0) or 0)
                ct_pos_id = int(ct.get("position_id", 0) or 0)
                ct_plan = str(ct.get("plan_id") or "").strip()
                if ct_plan and plan_id and ct_plan != plan_id:
                    continue
                if (
                    ct_tid in sibling_a_tickets
                    or (ct_pos_id > 0 and ct_pos_id in sibling_a_tickets)
                ) and cls._closed_trade_reached_tp1(
                    ct, side=side, open_price=open_price, tp1=tp1
                ):
                    return True, "split_leg_a_tp1_closed"
        elif not origin.from_signal_cmd and not sibling_a_tickets and comment.endswith("_B") and plan_id:
            # 无拆单 SIGNAL 记录且 active_tickets 已被清理掉 A 腿时，仅认同 plan_id 的 _A 腿 TP1 盈利平仓
            for ct in closed_trades:
                ct_tid = int(ct.get("ticket", 0) or 0)
                ct_pos_id = int(ct.get("position_id", 0) or 0)
                ct_plan = str(ct.get("plan_id") or "").strip()
                ct_comment = str(ct.get("comment") or "").strip()
                if ct_plan != plan_id or not ct_comment.endswith("_A"):
                    continue
                if tid in (ct_tid, ct_pos_id):
                    continue
                if ct_tid in live_ids or (ct_pos_id > 0 and ct_pos_id in live_ids):
                    continue
                if cls._closed_trade_reached_tp1(
                    ct, side=side, open_price=open_price, tp1=tp1
                ):
                    return True, "split_leg_a_tp1_closed"

        # 条件 B：实时盘口已触达原剧本 take_profit_1（严禁按 1.0R 触发）
        mark_price = bid if side == "BUY" else ask
        if mark_price <= 0:
            return False, ""

        if side == "BUY" and mark_price >= tp1:
            return True, "price_reached_plan_tp1"
        if side == "SELL" and mark_price <= tp1:
            return True, "price_reached_plan_tp1"

        return False, ""

    @staticmethod
    def _compute_safe_breakeven_sl(
        *,
        symbol: str,
        side: str,
        open_price: float,
        bid: float,
        ask: float,
    ) -> float | None:
        profile = get_symbol_profile(symbol)
        precision = max(0, int(profile.pricePrecision))
        point_size = 10.0 ** (-precision)
        min_stop_dist = max(point_size * _STOPLEVEL_MIN_POINTS, open_price * 0.0002)
        cushion = point_size * 2.0  # 2 微点手续费保护垫

        if side == "BUY":
            if bid <= 0:
                return None
            target = round(open_price + cushion, precision)
            if bid - target < min_stop_dist:
                return None
            return target

        if side == "SELL":
            if ask <= 0:
                return None
            target = round(open_price - cushion, precision)
            if target - ask < min_stop_dist:
                return None
            return target

        return None

    @staticmethod
    def _compute_atr(bars: list[dict[str, Any]]) -> float:
        if len(bars) < 15:
            return 0.0
        highs = [float(b.get("high", 0) or 0) for b in bars]
        lows = [float(b.get("low", 0) or 0) for b in bars]
        closes = [float(b.get("close", 0) or 0) for b in bars]
        if any(c <= 0 for c in closes[-15:]):
            return 0.0
        try:
            return float(_atr(highs, lows, closes, 14)[-1])
        except (IndexError, ValueError, ZeroDivisionError):
            return 0.0
