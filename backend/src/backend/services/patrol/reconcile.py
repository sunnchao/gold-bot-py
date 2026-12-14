"""巡检层拆单回报对账与平仓复盘记忆写入（Spec §5.2 / §6.1 / §7）。"""

from __future__ import annotations

import json
from typing import Any

from backend.agents.config.symbol_profile import canonicalize_broker_symbol, get_symbol_profile
from backend.persistence.records import EaRecord
from backend.persistence.store import EaStore
from backend.persistence.strategy_support import parse_split_leg_tickets
from backend.services.strategy.plan_cache import StrategyPlanStateManager

__all__ = [
    "parse_split_tickets",
    "reconcile_patrol_order_result",
    "record_closed_trades_to_memory",
]


def _ticket_from_command_id(command_id: str) -> int:
    """从命令 ID 里取出 ticket。

    pm_{account}_{symbol}_{ticket}_{action}_{reason}_{minute}
    cancel_superseded_{account}_{symbol}_{ticket}_{epoch}

    pm 指令的 payload 里 ticket 字段常常是 0（只有 command_id 带 ticket），
    取不到就会让 active_tickets 永远清不掉，同一张挂单被反复取消。
    """
    parts = command_id.split("_")
    if len(parts) >= 4 and parts[0] == "pm":
        try:
            return int(float(parts[3]))
        except ValueError:
            return 0
    if len(parts) >= 5 and parts[0] == "cancel" and parts[1] == "superseded":
        try:
            return int(float(parts[4]))
        except ValueError:
            return 0
    return 0


def _resolve_cancelled_ticket(cmd: dict[str, Any], ticket: int | None, command_id: str) -> int:
    for raw in (cmd.get("ticket"), ticket):
        if isinstance(raw, bool):
            continue
        if isinstance(raw, (int, float)) and raw > 0:
            return int(raw)
    return _ticket_from_command_id(command_id)


def _already_gone(error_text: str) -> bool:
    """EA 回报"目标已经不在了"——对 CANCEL_PENDING 而言等价于成功。

    EA 原话：❌ 取消挂单：找不到订单 #1241857146 → error_text=order_not_found
    """
    text = (error_text or "").strip().lower()
    if not text:
        return False
    return any(
        marker in text
        for marker in ("order_not_found", "not_found", "not found", "找不到订单", "no such order", "invalid_ticket")
    )


def parse_split_tickets(ticket: int | None, error_text: str) -> list[int]:
    """解析 EA `/order_result` 拆单回报，合并主 ticket 与 A/B 双腿 ticket 并保持有序去重。

    支持格式：
    - `split;A=1001_0.06;B=1002_0.04`
    - `split_pending;A=2001_0.06;B=2002_0.04`
    - 无拆单仅 `ticket=1001`
    """
    return parse_split_leg_tickets(ticket, error_text)[2]


async def reconcile_patrol_order_result(
    store: EaStore,
    state_manager: StrategyPlanStateManager,
    account_id: str,
    command_id: str,
    result: str,
    ticket: int | None,
    error_text: str,
) -> dict[str, Any]:
    """根据 EA `/order_result` 回报更新 `strategy_plans.active_tickets` 与配额状态。

    规则（Spec §6.1）：
    - `SIGNAL` 成交/挂单成功：解析 `_A/_B` 双腿 ticket 并追加到 `active_tickets`，Write-Through Redis。
    - `CANCEL_PENDING` 成功：从 `active_tickets` 剔除对应 ticket；若本次属于巡检战术主动撤单
      （非 `strategic_supersede`）、双腿挂单均已撤销、剧本仍处于 `active` 且未关联已成交开/平仓，
      则释放 `orders_placed = 0` 允许巡检层重新入场；已成交并平仓的订单绝不释放配额。
    """
    cmd = await store.get_command(command_id)
    if cmd is None:
        return {"handled": False, "reason": "command_not_found"}

    action = str(cmd.get("action", "")).strip().upper()
    res_upper = result.strip().upper()
    plan_id = str(cmd.get("plan_id") or "").strip()
    symbol = str(cmd.get("symbol") or "").strip().upper()

    if action == "SIGNAL" and plan_id:
        if res_upper not in ("OK", "PARTIAL", "FILLED", "ACKED"):
            # 下单失败（risk_check_failed / split_all_failed / ERROR …）：没有任何 ticket
            # 落地，必须把 CAS 抢占的配额退回去。否则这笔剧本余下时间全被 quota_exhausted
            # 锁死——生产 2026-12-08 13:30 GOLDM# split_all_failed 后 orders_placed=1/1，
            # 巡检再也无法重试。只在 active_tickets 为空时退还，避免误放已成交的单。
            plan = await store.get_strategy_plan(plan_id)
            if plan is None:
                return {"handled": False, "reason": f"signal_{res_upper.lower()}_plan_missing"}
            existing = [int(t) for t in (plan.get("active_tickets") or []) if int(t) > 0]
            placed = int(plan.get("orders_placed", 0) or 0)
            if existing or placed <= 0:
                return {"handled": False, "reason": f"signal_result_{res_upper.lower()}"}
            updated = await store.update_strategy_plan_execution(plan_id, orders_placed=placed - 1)
            if updated is not None:
                await state_manager.sync_plan(updated)
            return {
                "handled": True,
                "action": "signal_failed_quota_released",
                "plan_id": plan_id,
                "orders_placed": max(0, placed - 1),
                "error_text": error_text,
            }
        tickets = parse_split_tickets(ticket, error_text)
        if not tickets:
            return {"handled": False, "reason": "no_tickets_reported"}
        plan = await store.get_strategy_plan(plan_id)
        if plan is None:
            return {"handled": False, "reason": "plan_not_found"}
        existing = [int(t) for t in (plan.get("active_tickets") or []) if int(t) > 0]
        merged = list(dict.fromkeys([*existing, *tickets]))
        updated = await store.update_strategy_plan_execution(plan_id, active_tickets=merged)
        if updated is not None:
            await state_manager.sync_plan(updated)
        return {
            "handled": True,
            "action": "recorded_tickets",
            "plan_id": plan_id,
            "active_tickets": merged,
        }

    if action == "CANCEL_PENDING" and (res_upper in ("OK", "ACKED", "DONE") or _already_gone(error_text)):
        # order_not_found 说明挂单已经不在了（EA 收到重复的取消指令，第一笔已成功删单）。
        # 目标已达成 = 幂等成功，否则 active_tickets 永远留着幽灵 ticket，
        # 每轮巡检/剧本更替都会对着它再发一次取消，日志刷 ❌ 找不到订单。
        cancelled_tid = _resolve_cancelled_ticket(cmd, ticket, command_id)
        plan = (
            await store.get_strategy_plan(plan_id)
            if plan_id
            else (await store.get_active_plan(account_id, symbol) if symbol else None)
        )
        if plan is None:
            return {"handled": False, "reason": "plan_not_found"}
        target_plan_id = str(plan["plan_id"])
        plan_symbol = str(plan.get("symbol") or symbol).strip().upper()
        existing = [int(t) for t in (plan.get("active_tickets") or []) if int(t) > 0]

        # 被取消的 ticket 必须属于本剧本才动它的配额。否则（上一份剧本 / 手工单 /
        # 已成交转持仓的 ticket）remaining 恰好为空会把 orders_placed 清零，
        # 让本剧本在白名单之外再下一次单 —— 只有判重才是安全的。
        if cancelled_tid > 0 and cancelled_tid not in existing:
            return {
                "handled": True,
                "action": "cancelled_pending_not_tracked",
                "plan_id": target_plan_id,
                "ticket": cancelled_tid,
                "active_tickets": existing,
            }

        remaining = [t for t in existing if t != cancelled_tid] if cancelled_tid > 0 else list(existing)

        is_supersede = (
            str(cmd.get("cancel_origin", "")).strip().lower() == "strategic_supersede"
            or command_id.startswith("cancel_superseded_")
        )
        is_invalidation = str(cmd.get("cancel_origin", "")).strip().lower() == "hard_invalidation"

        release_quota = False
        if (
            str(plan.get("status", "")).strip().lower() == "active"
            and not is_supersede
            and not is_invalidation
            and len(remaining) == 0
        ):
            has_live_or_closed = await _has_filled_trade_for_tickets(
                store=store,
                account_id=account_id,
                symbol=plan_symbol,
                candidate_tickets={*existing, *(set([cancelled_tid]) if cancelled_tid > 0 else set())},
            )
            release_quota = not has_live_or_closed

        updated = await store.update_strategy_plan_execution(
            target_plan_id,
            active_tickets=remaining,
            orders_placed=0 if release_quota else None,
        )
        if updated is not None:
            await state_manager.sync_plan(updated)
        return {
            "handled": True,
            "action": "cancelled_pending_reconciled",
            "plan_id": target_plan_id,
            "active_tickets": remaining,
            "quota_released": release_quota,
        }

    return {"handled": False, "reason": "untracked_action"}


async def _has_filled_trade_for_tickets(
    *,
    store: EaStore,
    account_id: str,
    symbol: str,
    candidate_tickets: set[int],
) -> bool:
    if not candidate_tickets:
        return False
    for pos in await store.get_positions(account_id, symbol):
        order_class = str(pos.get("order_class", "")).strip().lower()
        pos_type = str(pos.get("type", "")).strip().upper()
        is_pending = order_class == "pending" or "LIMIT" in pos_type or "STOP" in pos_type
        if is_pending:
            continue
        if int(pos.get("ticket", 0) or 0) in candidate_tickets:
            return True
    for trade in await store.list_closed_trades(account_id, limit=50):
        tid = int(trade.get("ticket", 0) or 0)
        pos_id = int(trade.get("position_id", 0) or 0)
        if tid in candidate_tickets or (pos_id > 0 and pos_id in candidate_tickets):
            return True
    return False


def _decode_plan_payload(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except (TypeError, ValueError):
            return {}
    return {}


def _resolve_canonical_account_symbol(
    raw_symbol: str,
    matched_plan: EaRecord | None,
    account_symbols: list[str],
) -> str:
    if matched_plan is not None:
        plan_sym = str(matched_plan.get("symbol") or "").strip().upper()
        if plan_sym:
            return plan_sym
    sym_upper = raw_symbol.strip().upper()
    target_canon = canonicalize_broker_symbol(sym_upper)
    for candidate in account_symbols:
        cand_up = candidate.strip().upper()
        if cand_up == sym_upper:
            return cand_up
    for candidate in account_symbols:
        cand_up = candidate.strip().upper()
        if cand_up and canonicalize_broker_symbol(cand_up) == target_canon:
            return cand_up
    return sym_upper


def _match_plan_for_closed_trade(
    trade: EaRecord,
    recent_plans: list[EaRecord],
    command_plan_by_ticket: dict[int, str],
    plans_by_id: dict[str, EaRecord],
) -> EaRecord | None:
    existing_plan_id = str(trade.get("plan_id") or "").strip()
    if existing_plan_id and existing_plan_id in plans_by_id:
        return plans_by_id[existing_plan_id]

    ticket = int(trade.get("ticket", 0) or 0)
    pos_id = int(trade.get("position_id", 0) or 0)
    probe_ids = [t for t in (pos_id, ticket) if t > 0]

    # 1) active_tickets 直接命中（兼容 MT4 order ticket 与 MT5 position_id）
    for pid in probe_ids:
        for plan in recent_plans:
            active = [int(t) for t in (plan.get("active_tickets") or []) if int(t) > 0]
            if pid in active:
                return plan

    # 2) 历史下单指令拆单号反查（即使 active_tickets 已被清理仍可追溯）
    for pid in probe_ids:
        cmd_plan_id = command_plan_by_ticket.get(pid)
        if cmd_plan_id and cmd_plan_id in plans_by_id:
            return plans_by_id[cmd_plan_id]

    # 3) 旧版 MT5 EA 仅上报 dealTicket 无 position_id 时的同品种同向已下单剧本兜底匹配
    trade_canon = canonicalize_broker_symbol(str(trade.get("symbol") or ""))
    side = str(trade.get("side") or "").strip().upper()
    expected_bias = "buy" if side == "BUY" else ("sell" if side == "SELL" else "")
    if expected_bias and trade_canon:
        for plan in recent_plans:
            if canonicalize_broker_symbol(str(plan.get("symbol") or "")) != trade_canon:
                continue
            if str(plan.get("bias") or "").strip().lower() != expected_bias:
                continue
            if int(plan.get("orders_placed", 0) or 0) > 0 or (plan.get("active_tickets") or []):
                return plan
    return None


def _classify_close_outcome(
    *,
    side: str,
    open_p: float,
    close_p: float,
    profit: float,
    matched_plan: EaRecord | None,
) -> tuple[str, float | None]:
    realized_r: float | None = None
    outcome = "WIN" if profit > 0 else ("LOSS" if profit < 0 else "BE")
    if matched_plan is None or open_p <= 0 or close_p <= 0:
        return outcome, realized_r

    sl = float(matched_plan.get("stop_loss") or 0)
    tp1 = float(matched_plan.get("take_profit_1") or 0)
    tp2 = float(matched_plan.get("take_profit_2") or 0)
    inv = float(matched_plan.get("invalidation_price") or 0)
    signed_move = (close_p - open_p) if side == "BUY" else (open_p - close_p)

    if sl > 0 and abs(open_p - sl) > 1e-9:
        realized_r = round(signed_move / abs(open_p - sl), 2)

    tol = max(open_p * 0.0005, 1e-5)
    if tp2 > 0 and ((side == "BUY" and close_p >= tp2 - tol) or (side == "SELL" and close_p <= tp2 + tol)):
        outcome = "TP2"
    elif tp1 > 0 and ((side == "BUY" and close_p >= tp1 - tol) or (side == "SELL" and close_p <= tp1 + tol)):
        outcome = "TP1"
    elif abs(close_p - open_p) <= tol * 1.5:
        outcome = "BE"
    elif sl > 0 and ((side == "BUY" and close_p <= sl + tol) or (side == "SELL" and close_p >= sl - tol)):
        outcome = "SL"
    elif inv > 0 and ((side == "BUY" and close_p <= inv + tol) or (side == "SELL" and close_p >= inv - tol)):
        outcome = "INVALIDATION_EXIT"
    return outcome, realized_r


async def record_closed_trades_to_memory(
    store: EaStore,
    account_id: str,
    seen_tickets: set[tuple[str, int]] | None = None,
    state_manager: StrategyPlanStateManager | None = None,
) -> int:
    """将已平仓 `ai_signal` 交易因果归因（关联 `plan_id` / `skills_used` / `R`）幂等写入记忆表。"""
    trades = await store.list_closed_trades(account_id, limit=50)
    if not trades:
        return 0

    recent_plans = await store.list_strategy_plans(account_id, limit=40)
    plans_by_id = {str(p["plan_id"]): p for p in recent_plans if p.get("plan_id")}
    account_symbols = await store.list_symbols(account_id)

    command_plan_by_ticket: dict[int, str] = {}
    for cmd in await store.list_commands(account_id):
        if str(cmd.get("action") or "").strip().upper() != "SIGNAL":
            continue
        c_plan = str(cmd.get("plan_id") or "").strip()
        if not c_plan:
            continue
        raw_tid = cmd.get("ticket")
        main_tid = int(raw_tid) if isinstance(raw_tid, (int, float)) and not isinstance(raw_tid, bool) else None
        for parsed_tid in parse_split_tickets(main_tid, str(cmd.get("error_text") or "")):
            command_plan_by_ticket.setdefault(parsed_tid, c_plan)

    logged = 0
    existing_by_sym: dict[str, str] = {}
    acc_upper = account_id.strip().upper()

    for trade in reversed(trades):
        strategy = str(trade.get("strategy", "")).strip().lower()
        comment = str(trade.get("comment", "") or "").strip()
        if strategy != "ai_signal" and not comment.startswith("GB_ai_signal"):
            continue
        ticket = int(trade.get("ticket", 0) or 0)
        if ticket <= 0:
            continue
        raw_sym = str(trade.get("symbol", "")).strip().upper()
        if not raw_sym:
            continue
        key = (acc_upper, ticket)
        if seen_tickets is not None and key in seen_tickets:
            continue

        existing_pid = str(trade.get("plan_id") or "").strip()
        if existing_pid and existing_pid not in plans_by_id:
            loaded_existing = await store.get_strategy_plan(existing_pid)
            if loaded_existing is not None:
                plans_by_id[existing_pid] = loaded_existing
        for pid in (int(trade.get("position_id", 0) or 0), ticket):
            if pid <= 0:
                continue
            cmd_plan_id = command_plan_by_ticket.get(pid)
            if cmd_plan_id and cmd_plan_id not in plans_by_id:
                loaded_plan = await store.get_strategy_plan(cmd_plan_id)
                if loaded_plan is not None:
                    plans_by_id[cmd_plan_id] = loaded_plan

        matched_plan = _match_plan_for_closed_trade(
            trade, recent_plans, command_plan_by_ticket, plans_by_id
        )
        resolved_plan_id = (
            str(matched_plan["plan_id"])
            if matched_plan is not None and matched_plan.get("plan_id")
            else (str(trade.get("plan_id")).strip() if trade.get("plan_id") else None)
        )
        sym_upper = _resolve_canonical_account_symbol(raw_sym, matched_plan, account_symbols)

        # 回写 plan_id 到 closed_trades 以便长期绩效统计与驾驶舱归因查询
        if resolved_plan_id and trade.get("plan_id") != resolved_plan_id:
            await store.save_closed_trade({**trade, "plan_id": resolved_plan_id, "strategy": "ai_signal"})

        # 清理已平仓订单在原剧本 active_tickets 中的残留
        if matched_plan is not None and resolved_plan_id:
            pos_id = int(trade.get("position_id", 0) or 0)
            active_list = [int(t) for t in (matched_plan.get("active_tickets") or []) if int(t) > 0]
            cleaned_active = [t for t in active_list if t not in {ticket, pos_id}]
            if len(cleaned_active) != len(active_list):
                updated_plan = await store.update_strategy_plan_execution(
                    resolved_plan_id, active_tickets=cleaned_active
                )
                matched_plan["active_tickets"] = cleaned_active
                if updated_plan is not None and state_manager is not None:
                    if str(updated_plan.get("status", "")).lower() in ("active", "refreshing"):
                        await state_manager.sync_plan(updated_plan)

        if sym_upper not in existing_by_sym:
            recent = await store.get_recent_memory_logs(
                account_id, sym_upper, limit=25, event_types=("trade_closed",)
            )
            existing_by_sym[sym_upper] = "\n".join(str(r.get("summary", "")) for r in recent)
        if f"#{ticket}" in existing_by_sym[sym_upper]:
            if seen_tickets is not None:
                seen_tickets.add(key)
            continue

        precision = max(0, int(get_symbol_profile(sym_upper).pricePrecision))
        side = str(trade.get("side", "")).strip().upper() or "TRADE"
        open_p = float(trade.get("open_price", 0) or 0)
        close_p = float(trade.get("close_price", 0) or 0)
        profit = float(trade.get("profit", 0) or 0)
        duration = int(trade.get("duration_min", 0) or 0)

        outcome_tag, realized_r = _classify_close_outcome(
            side=side, open_p=open_p, close_p=close_p, profit=profit, matched_plan=matched_plan
        )
        r_part = f" R={realized_r:+.2f}R" if realized_r is not None else ""
        skills_part = ""
        if matched_plan is not None:
            payload = _decode_plan_payload(matched_plan.get("plan_payload_json"))
            skills = payload.get("skills_used")
            if isinstance(skills, list) and skills:
                skills_part = f" skills=[{','.join(str(s) for s in skills[:3])}]"

        summary = (
            f"已平仓 #{ticket} [{outcome_tag}] {side} "
            f"{open_p:.{precision}f}->{close_p:.{precision}f} "
            f"盈亏={profit:+.2f}{r_part} 持仓={duration}min{skills_part}"
        )
        await store.save_strategy_memory_log(
            {
                "account_id": acc_upper,
                "symbol": sym_upper,
                "plan_id": resolved_plan_id,
                "event_type": "trade_closed",
                "summary": summary,
                "dedupe_key": f"trade_closed:{ticket}",
            }
        )
        existing_by_sym[sym_upper] += f"\n{summary}"
        if seen_tickets is not None:
            seen_tickets.add(key)
        logged += 1
    return logged
