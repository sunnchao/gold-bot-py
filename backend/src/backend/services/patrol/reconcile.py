"""巡检层拆单回报对账与平仓复盘记忆写入（Spec §5.2 / §6.1 / §7）。"""

from __future__ import annotations

import re
from typing import Any

from backend.persistence.store import EaStore
from backend.services.strategy.plan_cache import StrategyPlanStateManager

__all__ = [
    "parse_split_tickets",
    "reconcile_patrol_order_result",
    "record_closed_trades_to_memory",
]

_LEG_A_RE = re.compile(r"A=(\d+)")
_LEG_B_RE = re.compile(r"B=(\d+)")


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
    out: list[int] = []
    for regex in (_LEG_A_RE, _LEG_B_RE):
        match = regex.search(error_text or "")
        if match:
            val = int(match.group(1))
            if val > 0 and val not in out:
                out.append(val)
    if ticket is not None and not isinstance(ticket, bool):
        main_tid = int(ticket)
        if main_tid > 0 and main_tid not in out:
            out.append(main_tid)
    return out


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
        if int(trade.get("ticket", 0) or 0) in candidate_tickets:
            return True
    return False


async def record_closed_trades_to_memory(
    store: EaStore,
    account_id: str,
    seen_tickets: set[tuple[str, int]] | None = None,
) -> int:
    """将已平仓的 `ai_signal` 交易摘要幂等写入 `strategy_memory_logs`（Spec §5.2）。"""
    trades = await store.list_closed_trades(account_id, limit=50)
    logged = 0
    existing_by_sym: dict[str, str] = {}

    for trade in reversed(trades):
        strategy = str(trade.get("strategy", "")).strip().lower()
        if strategy != "ai_signal":
            continue
        ticket = int(trade.get("ticket", 0) or 0)
        if ticket <= 0:
            continue
        sym_upper = str(trade.get("symbol", "")).strip().upper()
        if not sym_upper:
            continue
        key = (account_id.strip().upper(), ticket)
        if seen_tickets is not None and key in seen_tickets:
            continue

        if sym_upper not in existing_by_sym:
            recent = await store.get_recent_memory_logs(account_id, sym_upper, limit=20)
            existing_by_sym[sym_upper] = "\n".join(str(r.get("summary", "")) for r in recent)
        if f"#{ticket}" in existing_by_sym[sym_upper]:
            if seen_tickets is not None:
                seen_tickets.add(key)
            continue

        side = str(trade.get("side", "")).strip().upper() or "TRADE"
        open_p = float(trade.get("open_price", 0) or 0)
        close_p = float(trade.get("close_price", 0) or 0)
        profit = float(trade.get("profit", 0) or 0)
        duration = int(trade.get("duration_min", 0) or 0)
        summary = (
            f"已平仓 #{ticket} {side} {open_p:.2f}->{close_p:.2f} "
            f"盈亏={profit:+.2f} 持仓={duration}min"
        )
        await store.save_strategy_memory_log(
            {
                "account_id": account_id.strip().upper(),
                "symbol": sym_upper,
                "plan_id": None,
                "event_type": "trade_closed",
                "summary": summary,
            }
        )
        existing_by_sym[sym_upper] += f"\n{summary}"
        if seen_tickets is not None:
            seen_tickets.add(key)
        logged += 1
    return logged
