"""双层 AI 交易 Agent 智能驾驶舱与人机协同控制 API（Phase 3.3）。

提供多品种双层架构完整观测与人工干预接口（不改动既有 `/api/v1/overview|accounts|audit` 契约）：
- GET  /api/v1/agent/overview
- GET  /api/v1/agent/accounts/{account_id}
- POST /api/v1/agent/accounts/{account_id}/actions
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from backend.agents.config.symbol_profile import get_symbol_profile, normalize_tick_spread
from backend.persistence.records import EaRecord
from backend.persistence.store import EaStore
from backend.services.strategy.cross_asset import build_cross_asset_context
from backend.services.strategy.htf_cache import load_bars_ascending
from backend.services.strategy.macro_events import MacroEventService
from backend.services.strategy.service import (
    _summarize_active_plan,
    build_performance_calibration_summary,
)

__all__ = ["create_agent_cockpit_router"]


def _now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _decode_json_obj(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            val = json.loads(raw)
            return val if isinstance(val, dict) else {}
        except (TypeError, ValueError):
            return {}
    return {}


async def _discover_account_symbols_and_plans(
    store: EaStore, account_id: str
) -> tuple[list[str], list[EaRecord], dict[str, EaRecord]]:
    raw_syms, plans = await asyncio.gather(
        store.list_symbols(account_id),
        store.list_strategy_plans(account_id, limit=40),
    )
    seen: set[str] = set()
    ordered: list[str] = []
    for sym in raw_syms:
        up = sym.strip().upper()
        if up and up not in seen:
            seen.add(up)
            ordered.append(up)
    active_by_sym: dict[str, EaRecord] = {}
    for plan in plans:
        up = str(plan.get("symbol") or "").strip().upper()
        if up and up not in seen:
            seen.add(up)
            ordered.append(up)
        if up and str(plan.get("status") or "").lower() == "active" and up not in active_by_sym:
            active_by_sym[up] = plan
    if not ordered:
        for sym in await store.list_ai_symbols(account_id):
            up = sym.strip().upper()
            if up and up not in seen:
                seen.add(up)
                ordered.append(up)
    return ordered, plans, active_by_sym


def create_agent_cockpit_router(require_admin_guard: Any, translate_fn: Any) -> APIRouter:
    router = APIRouter(prefix="/api/v1/agent", tags=["agent-cockpit"])

    @router.get("/overview")
    async def agent_overview(request: Request) -> Response:
        guard = require_admin_guard(request.app.state, request)
        if guard is not None:
            return translate_fn(guard)

        store: EaStore = request.app.state.store
        arch_mode = str(getattr(request.app.state, "ai_architecture_mode", "dual_layer"))
        macro_svc = MacroEventService(store)
        account_ids, usd_macro, custom_blackouts = await asyncio.gather(
            store.list_account_ids(),
            macro_svc.get_window("XAUUSD"),
            store.list_macro_blackouts(active_after=int(time.time()) - 3600),
        )

        active_directional = 0
        active_holds = 0
        total_ai_trades = 0
        total_ai_wins = 0
        total_ai_profit = 0.0
        total_tokens_24h = 0
        patrol_action_counts: dict[str, int] = {}
        account_cards: list[dict[str, Any]] = []

        floor_24h_iso = datetime.fromtimestamp(time.time() - 86400, tz=UTC).strftime("%Y-%m-%d")
        query_sem = asyncio.Semaphore(8)

        async def _guarded(coro: Any) -> Any:
            async with query_sem:
                return await coro

        async def _fetch_account_bundle(acc_id: str) -> tuple[
            str, list[str], dict[str, EaRecord], list[dict[str, Any]], list[EaRecord], list[EaRecord]
        ]:
            raw_syms, plans, traces, plogs, ctrades = await asyncio.gather(
                _guarded(store.list_symbols(acc_id)),
                _guarded(store.list_strategy_plans(acc_id, limit=40)),
                _guarded(store.list_strategic_run_traces(acc_id, limit=30)),
                _guarded(store.list_patrol_logs(acc_id, limit=60)),
                _guarded(store.list_closed_trades(acc_id, limit=100)),
            )
            seen: set[str] = set()
            ordered: list[str] = []
            for sym in raw_syms:
                up = sym.strip().upper()
                if up and up not in seen:
                    seen.add(up)
                    ordered.append(up)
            active_by_sym: dict[str, EaRecord] = {}
            for p in plans:
                up = str(p.get("symbol") or "").strip().upper()
                if up and up not in seen:
                    seen.add(up)
                    ordered.append(up)
                if up and str(p.get("status") or "").lower() == "active" and up not in active_by_sym:
                    active_by_sym[up] = p
            return acc_id, ordered, active_by_sym, traces, plogs, ctrades

        bundles = await asyncio.gather(*(_fetch_account_bundle(acc_id) for acc_id in account_ids))

        for acc_id, symbols, active_by_sym, traces, plogs, ctrades in bundles:
            symbol_plans: list[dict[str, Any]] = []
            for sym in symbols:
                active = active_by_sym.get(sym)
                summarized = _summarize_active_plan(active)
                if summarized is not None:
                    if summarized["bias"] in ("buy", "sell"):
                        active_directional += 1
                    else:
                        active_holds += 1
                    symbol_plans.append({"symbol": sym, **summarized})
                else:
                    symbol_plans.append({"symbol": sym, "bias": "none", "plan_id": None})

            for tr in traces:
                if str(tr.get("created_at") or "") >= floor_24h_iso:
                    raw_usage = tr.get("usage")
                    usage: dict[str, Any] = raw_usage if isinstance(raw_usage, dict) else {}
                    total_tokens_24h += int(usage.get("totalTokens") or 0)

            for pl in plogs:
                act = str(pl.get("action_taken") or "unknown")
                patrol_action_counts[act] = patrol_action_counts.get(act, 0) + 1

            for ct in ctrades:
                strat = str(ct.get("strategy") or "").strip().lower()
                comm = str(ct.get("comment") or "").strip()
                if strat == "ai_signal" or comm.startswith("GB_ai_signal"):
                    total_ai_trades += 1
                    pnl = float(ct.get("profit", 0) or 0)
                    total_ai_profit += pnl
                    if pnl > 0:
                        total_ai_wins += 1

            account_cards.append(
                {
                    "account_id": acc_id,
                    "symbols": symbols,
                    "symbol_plans": symbol_plans,
                }
            )

        win_rate = round((total_ai_wins / total_ai_trades) * 100.0, 1) if total_ai_trades > 0 else 0.0
        return JSONResponse(
            status_code=200,
            content={
                "status": "OK",
                "generated_at": _now_iso(),
                "architecture_mode": arch_mode,
                "summary": {
                    "active_directional_plans": active_directional,
                    "active_hold_plans": active_holds,
                    "ai_closed_trades": total_ai_trades,
                    "ai_win_rate_pct": win_rate,
                    "ai_net_profit": round(total_ai_profit, 2),
                    "tokens_24h": total_tokens_24h,
                    "patrol_action_counts": patrol_action_counts,
                },
                "macro_window": usd_macro,
                "custom_blackouts": custom_blackouts,
                "accounts": account_cards,
            },
        )

    @router.get("/accounts/{account_id}")
    async def agent_account_cockpit(account_id: str, request: Request, symbol: str = "") -> Response:
        guard = require_admin_guard(request.app.state, request)
        if guard is not None:
            return translate_fn(guard)

        store: EaStore = request.app.state.store
        symbols, all_plans, active_by_sym = await _discover_account_symbols_and_plans(store, account_id)
        requested_sym = symbol.strip().upper()
        if requested_sym and requested_sym not in symbols:
            symbols.insert(0, requested_sym)
        selected_symbol = requested_sym or (symbols[0] if symbols else "XAUUSD")

        if selected_symbol not in active_by_sym:
            extra_active = await store.get_active_plan(account_id, selected_symbol)
            if extra_active is not None:
                active_by_sym[selected_symbol] = extra_active

        (
            (ticks_batch, raw_recent_plans, traces, patrol_logs_raw, outcome_logs),
            (review_logs, closed_trades, macro_window, cross_asset),
        ) = await asyncio.gather(
            asyncio.gather(
                asyncio.gather(*(store.get_latest_tick(account_id, s) for s in symbols)),
                store.list_strategy_plans(account_id, selected_symbol, limit=8),
                store.list_strategic_run_traces(account_id, selected_symbol, limit=8),
                store.list_patrol_logs(account_id, selected_symbol, limit=20),
                store.get_recent_memory_logs(
                    account_id,
                    selected_symbol,
                    limit=8,
                    event_types=("trade_closed", "invalidation", "patrol_entry"),
                ),
            ),
            asyncio.gather(
                store.get_recent_memory_logs(
                    account_id,
                    selected_symbol,
                    limit=6,
                    event_types=("strategic_review", "strategic_review_failed"),
                ),
                store.list_closed_trades(account_id, limit=60),
                MacroEventService(store).get_window(selected_symbol),
                build_cross_asset_context(store, account_id, selected_symbol),
            ),
        )
        ticks_by_sym = {s: (t or {}) for s, t in zip(symbols, ticks_batch, strict=True)}

        # 汇总该账户各品种轻量状态条（供顶部多品种标签栏即时展示方向与门禁态）
        symbol_tabs: list[dict[str, Any]] = []
        for sym in symbols:
            act_plan = active_by_sym.get(sym)
            plan_sum = _summarize_active_plan(act_plan)
            tick_raw = ticks_by_sym.get(sym, {})
            profile = get_symbol_profile(sym)
            symbol_tabs.append(
                {
                    "symbol": sym,
                    "name": profile.name,
                    "price_precision": profile.pricePrecision,
                    "bid": float(tick_raw.get("bid", 0) or 0),
                    "ask": float(tick_raw.get("ask", 0) or 0),
                    "bias": plan_sum["bias"] if plan_sum else "none",
                    "confidence": plan_sum["confidence"] if plan_sum else 0,
                    "gate_trigger_price": plan_sum.get("gate_trigger_price") if plan_sum else None,
                    "gate_triggered": plan_sum.get("gate_triggered") if plan_sum else False,
                    "orders_placed": plan_sum["orders_placed"] if plan_sum else 0,
                }
            )

        # 焦点品种完整双层智能详情
        sel_profile = get_symbol_profile(selected_symbol)
        sel_tick_raw = ticks_by_sym.get(selected_symbol, {})
        sel_tick = normalize_tick_spread(
            selected_symbol,
            bid=float(sel_tick_raw.get("bid", 0) or 0),
            ask=float(sel_tick_raw.get("ask", 0) or 0),
            raw_spread_points=float(sel_tick_raw.get("spread", 0) or 0),
        )
        sel_active_raw = active_by_sym.get(selected_symbol)
        sel_active = _summarize_active_plan(sel_active_raw)

        recent_plans: list[dict[str, Any]] = []
        for rp in raw_recent_plans:
            p_sum = _summarize_active_plan(rp)
            if p_sum is not None:
                p_sum["status"] = rp.get("status", "unknown")
                p_sum["skills_used"] = _decode_json_obj(rp.get("plan_payload_json")).get("skills_used", [])
                recent_plans.append(p_sum)

        patrol_logs: list[dict[str, Any]] = []
        for pl in patrol_logs_raw:
            patrol_logs.append(
                {
                    **pl,
                    "details": _decode_json_obj(pl.get("details_json")),
                }
            )

        calibration = build_performance_calibration_summary(
            closed_trades, all_plans or raw_recent_plans, selected_symbol
        )

        return JSONResponse(
            status_code=200,
            content={
                "status": "OK",
                "generated_at": _now_iso(),
                "architecture_mode": str(getattr(request.app.state, "ai_architecture_mode", "dual_layer")),
                "account_id": account_id,
                "symbols": symbols,
                "selected_symbol": selected_symbol,
                "symbol_profile": {
                    "symbol": sel_profile.symbol,
                    "name": sel_profile.name,
                    "asset_class": sel_profile.assetClass,
                    "price_precision": sel_profile.pricePrecision,
                },
                "symbol_tabs": symbol_tabs,
                "tick": sel_tick,
                "active_plan": sel_active,
                "recent_plans": recent_plans,
                "traces": traces,
                "patrol_logs": patrol_logs,
                "memory": {
                    "outcome_logs": outcome_logs,
                    "review_logs": review_logs,
                    "calibration": calibration,
                },
                "macro_window": macro_window,
                "cross_asset": cross_asset,
            },
        )

    @router.post("/accounts/{account_id}/actions")
    async def agent_account_action(account_id: str, request: Request) -> Response:
        guard = require_admin_guard(request.app.state, request)
        if guard is not None:
            return translate_fn(guard)

        try:
            body = await request.json()
        except ValueError:
            return JSONResponse(status_code=400, content={"status": "ERROR", "message": "invalid JSON"})
        if not isinstance(body, dict):
            return JSONResponse(status_code=400, content={"status": "ERROR", "message": "expected JSON object"})

        store: EaStore = request.app.state.store
        dual_runtime = getattr(request.app.state, "dual_runtime", None)
        action = str(body.get("action") or "").strip().lower()

        if action == "trigger_strategic_review":
            sym = str(body.get("symbol") or "").strip().upper()
            if not sym:
                return JSONResponse(status_code=400, content={"status": "ERROR", "message": "missing symbol"})
            if dual_runtime is None:
                return JSONResponse(
                    status_code=409,
                    content={"status": "ERROR", "message": "dual_layer runtime is not active"},
                )
            tf = str(body.get("timeframe") or "H1").strip().upper()
            if tf not in ("H1", "H4", "D1"):
                tf = "H1"
            bars = await load_bars_ascending(store, account_id, sym, tf, limit=3)
            if len(bars) >= 2:
                bar_ts = str(bars[-2].get("bar_time") or bars[-2].get("time") or int(time.time()))
            elif bars:
                bar_ts = str(bars[-1].get("bar_time") or bars[-1].get("time") or int(time.time()))
            else:
                bar_ts = str(int(time.time()))
            review_res = await dual_runtime.strategic_service.run_review(account_id, sym, tf, bar_ts)
            return JSONResponse(status_code=200, content={"status": "OK", "action": action, "result": review_res})

        if action == "invalidate_active_plan":
            sym = str(body.get("symbol") or "").strip().upper()
            if not sym:
                return JSONResponse(status_code=400, content={"status": "ERROR", "message": "missing symbol"})
            active = await store.get_active_plan(account_id, sym)
            if active is None:
                return JSONResponse(
                    status_code=200,
                    content={"status": "OK", "action": action, "invalidated": False, "reason": "no_active_plan"},
                )
            plan_id = str(active["plan_id"])
            if dual_runtime is not None:
                await dual_runtime.state_manager.invalidate_plan(account_id, sym, plan_id)
            else:
                await store.update_strategy_plan_status(plan_id, "invalidated")

            # 同步撤销该品种未成交 AI 挂单
            positions = await store.get_positions(account_id, sym)
            cancelled: list[int] = []
            payload = _decode_json_obj(active.get("plan_payload_json"))
            ea_sym = str(payload.get("ea_symbol") or sym)
            for pos in positions:
                ptype = str(pos.get("type") or "").strip().upper()
                cls = str(pos.get("order_class") or "").strip().lower()
                is_pend = cls == "pending" or "LIMIT" in ptype or "STOP" in ptype
                strat = str(pos.get("strategy") or "").strip().lower()
                comm = str(pos.get("comment") or "").strip()
                tid = int(pos.get("ticket", 0) or 0)
                if is_pend and tid > 0 and (strat == "ai_signal" or comm.startswith("GB_ai_signal")):
                    await store.enqueue_command(
                        account_id,
                        {
                            "command_id": f"manual_inv_cancel_{plan_id}_{tid}_{int(time.time())}",
                            "action": "CANCEL_PENDING",
                            "symbol": str(pos.get("symbol") or ea_sym),
                            "ticket": tid,
                            "strategy": "ai_signal",
                            "plan_id": plan_id,
                            "cancel_origin": "hard_invalidation",
                            "reason": "manual_operator_invalidation",
                        },
                    )
                    cancelled.append(tid)

            reason_note = str(body.get("reason") or "人工驾驶舱手动一键作废").strip()[:120]
            await store.save_strategy_memory_log(
                {
                    "account_id": account_id.strip().upper(),
                    "symbol": sym,
                    "plan_id": plan_id,
                    "event_type": "invalidation",
                    "summary": f"人工手动终止剧本 {plan_id}（{reason_note}），撤挂单 {len(cancelled)} 笔",
                }
            )
            return JSONResponse(
                status_code=200,
                content={
                    "status": "OK",
                    "action": action,
                    "invalidated": True,
                    "plan_id": plan_id,
                    "cancelled_pending_tickets": cancelled,
                },
            )

        if action == "add_macro_blackout":
            title = str(body.get("title") or "自定义高危事件黑窗").strip()[:100]
            currency = str(body.get("currency") or "USD").strip().upper() or "USD"
            duration_min = max(5, min(1440, int(body.get("duration_minutes", 60) or 60)))
            starts_in_min = int(body.get("starts_in_minutes", 0) or 0)
            now_sec = int(time.time())
            starts_at = int(body.get("starts_at") or (now_sec + starts_in_min * 60))
            ends_at = int(body.get("ends_at") or (starts_at + duration_min * 60))
            event_id = str(body.get("event_id") or f"custom_{uuid.uuid4().hex[:10]}")
            event: EaRecord = {
                "event_id": event_id,
                "title": title,
                "currency": currency,
                "severity": str(body.get("severity") or "CRITICAL").strip().upper(),
                "starts_at": starts_at,
                "ends_at": ends_at,
            }
            await store.save_macro_blackout(event)
            return JSONResponse(status_code=200, content={"status": "OK", "action": action, "event": event})

        if action == "delete_macro_blackout":
            event_id = str(body.get("event_id") or "").strip()
            if not event_id:
                return JSONResponse(status_code=400, content={"status": "ERROR", "message": "missing event_id"})
            deleted = await store.delete_macro_blackout(event_id)
            return JSONResponse(
                status_code=200,
                content={"status": "OK", "action": action, "deleted": deleted, "event_id": event_id},
            )

        return JSONResponse(status_code=400, content={"status": "ERROR", "message": f"unknown action: {action}"})

    return router
