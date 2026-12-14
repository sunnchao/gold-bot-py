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
from pathlib import Path
from typing import Any

from backend.agents.agents._support import get_symbol_profile
from backend.agents.config.symbol_profile import normalize_tick_spread
from backend.persistence.helpers import timestamp_millis
from backend.persistence.store import EaStore
from backend.persistence.strategy_support import broker_clock_offset_seconds
from backend.services.patrol.reconcile import parse_split_tickets
from backend.services.strategy.htf_cache import load_bars_ascending
from backend.services.strategy.plan_cache import StrategyPlanStateManager
from backend.services.strategy.skills_registry import parse_skill_markdown
from backend.trading_core.indicators.candlestick import (
    detect_all_candlestick_patterns,
    is_bearish,
    is_bullish,
)

__all__ = [
    "PATROL_ACTION_SCHEMA",
    "PatrolPipeline",
    "extract_patrol_candlestick_signals",
    "load_patrol_tactical_prompt",
]

_DEFAULT_PATROL_SKILL_PATH = (
    Path(__file__).resolve().parent / "skills" / "tactical-execution" / "SKILL.md"
)
_FALLBACK_PATROL_PROMPT = (
    "你是多品种（贵金属/外汇/股指/大宗商品）巡检层战术执行官。只能基于当前剧本方向、入场区、"
    "触发条件（plan.conditions）和近期 K 线形态，决定 HOLD、MARKET_ORDER、PENDING_ORDER 或 "
    "CANCEL_PENDING。若 plan.conditions 要求收线企稳或拒绝假突破而当前 K 线未满足，必须输出 HOLD。"
    "严禁自行计算或推测风控点位。"
)


def load_patrol_tactical_prompt(extra_dir: Path | str | None = None) -> str:
    """热加载巡检层战术执行 SKILL.md（支持 GB_PATROL_SKILLS_DIR 外部覆盖）。"""
    env_dir = (os.environ.get("GB_PATROL_SKILLS_DIR") or "").strip()
    override_root = Path(extra_dir) if extra_dir is not None else (Path(env_dir) if env_dir else None)
    candidates: list[Path] = []
    if override_root is not None:
        candidates.append(override_root / "tactical-execution" / "SKILL.md")
    candidates.append(_DEFAULT_PATROL_SKILL_PATH)
    for skill_path in candidates:
        if not skill_path.is_file():
            continue
        try:
            raw = skill_path.read_text(encoding="utf-8")
        except OSError:
            continue
        skill = parse_skill_markdown(
            raw, fallback_name="tactical-execution", source_path=str(skill_path)
        )
        if skill.enabled and skill.body:
            return skill.body
    return _FALLBACK_PATROL_PROMPT


def extract_patrol_candlestick_signals(recent_bars: list[dict[str, Any]]) -> dict[str, Any]:
    """对巡检近期 K 线预提取确定性反转/延续形态（末根与前一根），消除快模型裸读数字幻觉。"""
    valid: list[dict[str, float]] = []
    for bar in recent_bars:
        if not isinstance(bar, dict):
            continue
        try:
            o = float(bar.get("open", 0) or 0)
            h = float(bar.get("high", 0) or 0)
            lo = float(bar.get("low", 0) or 0)
            c = float(bar.get("close", 0) or 0)
        except (TypeError, ValueError):
            continue
        if h > 0 and lo > 0 and c > 0:
            valid.append({"open": o or c, "high": h, "low": lo, "close": c})

    def _tag(signals: list[str]) -> list[dict[str, str]]:
        return [
            {
                "pattern": sig,
                "bias": "bullish" if is_bullish(sig) else ("bearish" if is_bearish(sig) else "neutral"),
            }
            for sig in signals
        ]

    window = valid[-10:]
    avg_range = (sum(b["high"] - b["low"] for b in window) / len(window)) if window else 0.0
    candle_bars = [{**b, "atr": avg_range} for b in window]
    latest = (
        detect_all_candlestick_patterns(candle_bars, len(candle_bars) - 1)
        if len(candle_bars) >= 2
        else []
    )
    previous = (
        detect_all_candlestick_patterns(candle_bars, len(candle_bars) - 2)
        if len(candle_bars) >= 3
        else []
    )
    return {
        "latest_bar": _tag(latest),
        "previous_bar": _tag(previous),
    }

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

# 在途 SIGNAL 命令的判定窗口（秒）。超过窗口仍是 queued/delivered 的旧命令视为僵尸：
# EA 早已不会再执行它，但 list_commands 会把它当作"在途"永久阻断该品种的下单。
# 生产实测（2026-12-08）：2026-10-30 / 11-23 / 11-27 / 12-01 的 5 条 delivered 未 ack
# SIGNAL 让巡检层 7 天一次都没能下单。默认 6 小时 ≫ EA 轮询间隔(5s)+下单超时。
_INFLIGHT_TTL_DEFAULT_SECONDS = 6 * 3600.0


def _command_age_seconds(command: dict[str, Any], now_ts: float) -> float | None:
    """命令创建时间到现在的秒数；无法解析时返回 None（按"新命令"处理，保守阻断）。"""
    created = timestamp_millis(str(command.get("created_at", "") or ""))
    if created is None:
        return None
    return max(0.0, now_ts - created / 1000.0)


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


def _resolve_adaptive_zone_buffer(symbol: str, base_buf: float) -> float:
    """按品种量级自适应巡检近区缓冲区（兼容跨平台黄金、股指、5 位外汇直盘、日元交叉盘、白银与原油）。"""
    if base_buf <= 0:
        return 0.0
    profile = get_symbol_profile(symbol)
    canonical = str(profile.get("symbol") or "").upper()
    if canonical in ("XAUUSD", "GOLD"):
        return base_buf
    atr_ranges = profile.get("typical_atr_range") or {}
    if profile.get("asset_class") == "index":
        m15_max = float((atr_ranges.get("M15") or {}).get("max") or 0)
        return max(base_buf, m15_max) if m15_max > 0 else base_buf
    h1_max = float((atr_ranges.get("H1") or {}).get("max") or 0)
    if 0 < h1_max < base_buf:
        return h1_max
    return base_buf


def _symbol_price_precision(symbol: str) -> int:
    try:
        prec = int(get_symbol_profile(symbol).get("price_precision") or 2)
        return max(0, min(6, prec))
    except (TypeError, ValueError):
        return 2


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


def _bar_epoch_seconds(bar: dict[str, Any]) -> int | None:
    raw = bar.get("time", bar.get("bar_time"))
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = int(raw)
        return val if val > 0 else None
    text = str(raw).strip()
    if text.isdigit():
        val = int(text)
        return val if val > 0 else None
    ms = timestamp_millis(text)
    return int(ms // 1000) if ms is not None and ms > 0 else None


def _is_gate_trigger_reached(
    *,
    bias: str,
    gate_price: float,
    gate_mode: str,
    current_price: float,
    closed_bar_close: float,
    recent_bars: list[dict[str, Any]] | None,
    plan_bar_time: int,
) -> bool:
    """纯代码判定前置闯关门禁（摸到 touch 或收线越过 close_beyond）是否已满足。"""
    post_bars: list[dict[str, Any]] = []
    for bar in recent_bars or []:
        if not isinstance(bar, dict):
            continue
        b_sec = _bar_epoch_seconds(bar)
        if plan_bar_time > 0 and b_sec is not None and b_sec < plan_bar_time:
            continue
        post_bars.append(bar)

    mode = gate_mode.strip().lower()
    if bias == "buy":
        if mode == "close_beyond":
            return (closed_bar_close >= gate_price) or any(
                float(b.get("close", 0) or 0) >= gate_price for b in post_bars
            )
        return (
            (current_price >= gate_price)
            or (closed_bar_close >= gate_price)
            or any(float(b.get("high", 0) or 0) >= gate_price for b in post_bars)
        )

    if mode == "close_beyond":
        return (0 < closed_bar_close <= gate_price) or any(
            0 < float(b.get("close", 0) or 0) <= gate_price for b in post_bars
        )
    return (
        (0 < current_price <= gate_price)
        or (0 < closed_bar_close <= gate_price)
        or any(0 < float(b.get("low", 0) or 0) <= gate_price for b in post_bars)
    )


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
        inflight_ttl_seconds: float | None = None,
        position_monitor: Any = None,
        macro_events: Any = None,
        on_invalidation_review: Any = None,
    ) -> None:
        self._store = store
        self._ai = ai_client
        self._state_manager = state_manager or StrategyPlanStateManager(store)
        self._zone_buffer = zone_buffer
        self._cooldown_seconds = max(0, int(cooldown_seconds))
        self._enqueue_commands = enqueue_commands
        self._inflight_ttl_seconds = inflight_ttl_seconds
        self._position_monitor = position_monitor
        self._macro_events = macro_events
        self._on_invalidation_review = on_invalidation_review
        self._last_dispatch_ts: dict[tuple[str, str, str], float] = {}
        self.on_command: Any = None

    async def _log_patrol(
        self,
        *,
        account_id: str,
        symbol: str,
        plan_id: str,
        timeframe: str,
        bar_time: str,
        action_taken: str,
        summary: str,
        details: dict[str, Any] | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """把一次巡检决策落 patrol_logs（静默失败：日志写不进去不能反过来阻断交易）。

        历史缺陷：巡检层的各类"阻断/跳过"只返回 dict 不落库，7 天无单在日志与库里
        完全不可见。凡是决策点都要留痕。
        """
        payload = {
            "account_id": account_id,
            "symbol": symbol,
            "plan_id": plan_id,
            "trigger_type": "patrol",
            "tier": "patrol",
            "alert_level": "silent",
            "action_taken": action_taken,
            "summary": summary,
            "timeframe": timeframe,
            "bar_time": bar_time,
            "details": {"plan_id": plan_id, "timeframe": timeframe, "bar_time": bar_time, **(details or {})},
        }
        try:
            await self._store.save_patrol_log(payload)
        except Exception:  # noqa: BLE001 — 留痕失败不得影响交易主流程
            _logger.warning("patrol log write failed account=%s symbol=%s action=%s", account_id, symbol, action_taken)
        result = dict(extra or {})
        result.setdefault("action", action_taken)
        return result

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
        p_dec = _symbol_price_precision(sym_upper)

        # ── 步骤 1：读单活剧本（先检查刷新屏障态） ────────────────────────────
        refreshing = await self._state_manager.is_refreshing(account_id, sym_upper)
        plan = (
            await self._state_manager.get_current_plan_for_invalidation(account_id, sym_upper)
            if refreshing
            else await self._state_manager.get_active_plan(account_id, sym_upper)
        )
        if plan is None:
            return await self._log_patrol(
                account_id=acct_upper,
                symbol=sym_upper,
                plan_id="-",
                timeframe=timeframe,
                bar_time=bar_time,
                action_taken="pause_new_entry" if refreshing else "no_plan",
                summary=(
                    f"{'战略刷新中，暂停新开仓' if refreshing else '无活跃剧本，巡检退出'}"
                ),
            )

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
            closed_positions: list[int] = []
            if self._position_monitor is not None and open_ai_positions:
                closed_positions = await self._position_monitor.close_invalidated_plan_positions(
                    account_id=account_id,
                    symbol=sym_upper,
                    plan=plan,
                    open_ai_positions=open_ai_positions,
                    ea_symbol=target_symbol,
                )
            triggered_review = False
            if self._on_invalidation_review is not None:
                outcome = self._on_invalidation_review(account_id, sym_upper)
                if inspect.isawaitable(outcome):
                    triggered_review = bool(await outcome)
                else:
                    triggered_review = bool(outcome)

            close_note = f"，平掉在途单 {closed_positions}" if closed_positions else ""
            await self._store.save_strategy_memory_log(
                {
                    "account_id": acct_upper,
                    "symbol": sym_upper,
                    "plan_id": plan_id,
                    "event_type": "invalidation",
                    "summary": (
                        f"硬失效熔断: {bias.upper()} 剧本收盘价 {closed_bar_close} "
                        f"{'<=' if bias == 'buy' else '>='} 失效位 {inv_price}，"
                        f"撤销 {len(tickets_to_cancel)} 个挂单{close_note}"
                    ),
                }
            )
            return {
                "action": "invalidated",
                "cancelled_tickets": tickets_to_cancel,
                "closed_positions": closed_positions,
                "triggered_strategic_review": triggered_review,
            }

        if refreshing:
            return await self._log_patrol(
                account_id=acct_upper,
                symbol=sym_upper,
                plan_id=plan_id,
                timeframe=timeframe,
                bar_time=bar_time,
                action_taken="pause_new_entry",
                summary="战略层刷新中（refreshing 屏障），暂停新开仓",
            )
        if bias == "hold":
            return await self._log_patrol(
                account_id=acct_upper,
                symbol=sym_upper,
                plan_id=plan_id,
                timeframe=timeframe,
                bar_time=bar_time,
                action_taken="plan_hold",
                summary="剧本 bias=hold，巡检不下单",
                extra={"action": "HOLD", "reason": "plan_hold"},
            )

        # ── 步骤 3：四重防重与保本 + 区间不重叠加仓门禁 ───────────────────────────
        if not skip_bar_claim:
            claimed = await self._store.claim_bar_close_event(account_id, sym_upper, "patrol", bar_time)
            if not claimed:
                return await self._log_patrol(
                    account_id=acct_upper,
                    symbol=sym_upper,
                    plan_id=plan_id,
                    timeframe=timeframe,
                    bar_time=bar_time,
                    action_taken="skipped_idempotent",
                    summary=f"同一 bar_time {bar_time} 已巡检过（幂等锁①）",
                )

        if self._cooldown_seconds > 0:
            last_ts = self._last_dispatch_ts.get((acct_upper, sym_upper, bias))
            if last_ts is not None and (time.monotonic() - last_ts) < self._cooldown_seconds:
                return await self._log_patrol(
                    account_id=acct_upper,
                    symbol=sym_upper,
                    plan_id=plan_id,
                    timeframe=timeframe,
                    bar_time=bar_time,
                    action_taken="skipped_cooldown",
                    summary=f"下发冷却中（{self._cooldown_seconds}s）",
                )

        orders_placed = int(plan.get("orders_placed", 0) or 0)
        max_orders = int(plan.get("max_orders", 1) or 1)
        if orders_placed >= max_orders:
            return await self._log_patrol(
                account_id=acct_upper,
                symbol=sym_upper,
                plan_id=plan_id,
                timeframe=timeframe,
                bar_time=bar_time,
                action_taken="quota_exhausted",
                summary=f"剧本配额已用 {orders_placed}/{max_orders}（防重锁③）",
            )

        # 检查同品种队列中是否存在在途开仓指令（queued / delivered），
        # 但只认"真正还在途"的：超过 inflight_ttl 的僵尸命令不再阻断下单。
        # 否则 EA 丢一次 ack 就会让该品种永久无法下单（生产 2026-12-08 实例）。
        now_ts = time.time()
        inflight_ttl = (
            float(self._inflight_ttl_seconds)
            if self._inflight_ttl_seconds is not None
            else _env_float("GB_PATROL_INFLIGHT_TTL_SECONDS", _INFLIGHT_TTL_DEFAULT_SECONDS)
        )
        for cmd in await self._store.list_commands(account_id):
            cmd_status = str(cmd.get("status", "")).strip().lower()
            cmd_sym = str(cmd.get("symbol", "")).strip().upper()
            cmd_action = str(cmd.get("action", "")).strip().upper()
            if not (
                cmd_status in ("queued", "delivered")
                and cmd_action == "SIGNAL"
                and (not cmd_sym or cmd_sym in (sym_upper, target_symbol.strip().upper()))
            ):
                continue
            age = _command_age_seconds(cmd, now_ts)
            if age is not None and age >= inflight_ttl:
                await self._log_patrol(
                    account_id=acct_upper,
                    symbol=sym_upper,
                    plan_id=plan_id,
                    timeframe=timeframe,
                    bar_time=bar_time,
                    action_taken="ignored_stale_inflight",
                    summary=(
                        f"忽略僵尸在途 SIGNAL {cmd.get('command_id')} "
                        f"(status={cmd_status}, 已 {age / 3600:.1f}h ≥ TTL {inflight_ttl / 3600:.1f}h)"
                    ),
                    details={"command_id": cmd.get("command_id"), "age_seconds": round(age, 1)},
                )
                continue
            return await self._log_patrol(
                account_id=acct_upper,
                symbol=sym_upper,
                plan_id=plan_id,
                timeframe=timeframe,
                bar_time=bar_time,
                action_taken="blocked_inflight_command",
                summary=(
                    f"在途 SIGNAL 阻断下单 {cmd.get('command_id')} "
                    f"(status={cmd_status}, age={age if age is None else round(age / 60.0, 1)}min)"
                ),
                details={
                    "action": "blocked_inflight_command",
                    "command_id": cmd.get("command_id"),
                    "command_status": cmd_status,
                    "age_seconds": None if age is None else round(age, 1),
                },
                extra={"action": "blocked_inflight_command", "command_id": cmd.get("command_id")},
            )

        # 存活 AI 持仓：任一未推保本 OR 持仓开仓价落入新剧本入场区 → 阻断加仓
        zone_low = float(plan.get("entry_zone_low") or 0)
        zone_high = float(plan.get("entry_zone_high") or 0)
        for pos in open_ai_positions:
            pos_type = str(pos.get("type", "BUY")).strip().upper()
            pos_sl = float(pos.get("sl", 0) or 0)
            pos_open = float(pos.get("open_price", 0) or 0)
            is_be = (pos_sl >= pos_open > 0) if "BUY" in pos_type else (0 < pos_sl <= pos_open)
            if not is_be:
                return await self._log_patrol(
                    account_id=acct_upper,
                    symbol=sym_upper,
                    plan_id=plan_id,
                    timeframe=timeframe,
                    bar_time=bar_time,
                    action_taken="blocked_unprotected_position",
                    summary=f"存活 AI 持仓 #{pos.get('ticket')} 未推保本（防重锁④）",
                    details={"ticket": pos.get("ticket"), "sl": pos_sl, "open_price": pos_open},
                )
            if zone_low > 0 and zone_high > 0 and zone_low <= pos_open <= zone_high:
                return await self._log_patrol(
                    account_id=acct_upper,
                    symbol=sym_upper,
                    plan_id=plan_id,
                    timeframe=timeframe,
                    bar_time=bar_time,
                    action_taken="blocked_overlapping_zone",
                    summary=f"持仓 #{pos.get('ticket')} 开仓价 {pos_open} 落在新剧本入场区",
                    details={"ticket": pos.get("ticket"), "open_price": pos_open},
                )

        # ── 步骤 3.5：高危宏观事件黑窗阻断（CPI / 非农 NFP / FOMC / 自定义黑窗） ──────
        if self._macro_events is not None:
            macro_window = await self._macro_events.get_window(sym_upper)
            if macro_window.get("blackout_active") is True:
                active_titles = ", ".join(
                    str(e.get("title", "Macro Event"))
                    for e in (macro_window.get("active_events") or [])
                )
                return await self._log_patrol(
                    account_id=acct_upper,
                    symbol=sym_upper,
                    plan_id=plan_id,
                    timeframe=timeframe,
                    bar_time=bar_time,
                    action_taken="blocked_macro_blackout",
                    summary=f"高危宏观数据黑窗禁开新仓（{active_titles}），0 token 退出",
                    details={"macro_window": macro_window},
                )

        # ── 步骤 4：前置闯关门禁 + 严格近区预筛（0 token 直接退出） ───────────────────
        gate_price = float(plan_payload.get("gate_trigger_price") or 0)
        gate_mode = str(plan_payload.get("gate_trigger_mode") or "touch").strip().lower()
        gate_triggered = bool(plan_payload.get("gate_triggered", False))
        if gate_price > 0 and not gate_triggered:
            plan_bar_sec = int(plan.get("bar_time") or 0)
            reached = _is_gate_trigger_reached(
                bias=bias,
                gate_price=gate_price,
                gate_mode=gate_mode,
                current_price=current_price,
                closed_bar_close=closed_bar_close,
                recent_bars=recent_bars,
                plan_bar_time=plan_bar_sec,
            )
            if not reached:
                return await self._log_patrol(
                    account_id=acct_upper,
                    symbol=sym_upper,
                    plan_id=plan_id,
                    timeframe=timeframe,
                    bar_time=bar_time,
                    action_taken="awaiting_gate_trigger",
                    summary=(
                        f"尚未触达前置闯关门禁 {gate_price:.{p_dec}f} (mode={gate_mode}, "
                        f"现价 {current_price:.{p_dec}f}, 收盘 {closed_bar_close:.{p_dec}f})，0 token 等待闯关确认"
                    ),
                    details={
                        "gate_trigger_price": gate_price,
                        "gate_trigger_mode": gate_mode,
                        "current_price": current_price,
                        "closed_bar_close": closed_bar_close,
                    },
                )
            plan_payload = {
                **plan_payload,
                "gate_triggered": True,
                "gate_triggered_bar_time": str(bar_time),
            }
            plan = {**plan, "plan_payload_json": plan_payload}
            await self._store.save_strategy_plan(plan)
            await self._state_manager.sync_plan(plan)

        prefilter_enabled = _env_bool(
            "GB_PATROL_PREFILTER_ENABLED", True, fallback_name="GB_M5_PREFILTER_ENABLED"
        )
        if self._zone_buffer is not None:
            buf = float(self._zone_buffer)
        else:
            base_buf = _env_float("GB_PATROL_ZONE_BUFFER", _ZONE_BUFFER_DEFAULT)
            buf = _resolve_adaptive_zone_buffer(sym_upper, base_buf)
        if prefilter_enabled and (current_price < zone_low - buf or current_price > zone_high + buf):
            return await self._log_patrol(
                account_id=acct_upper,
                symbol=sym_upper,
                plan_id=plan_id,
                timeframe=timeframe,
                bar_time=bar_time,
                action_taken="out_of_zone",
                summary=(
                    f"现价 {current_price:.{p_dec}f} 不在入场区 [{zone_low:.{p_dec}f}, {zone_high:.{p_dec}f}]±{buf:g}，"
                    "0 token 退出"
                ),
                details={"current_price": current_price, "zone_low": zone_low, "zone_high": zone_high, "buffer": buf},
            )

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
            return await self._log_patrol(
                account_id=acct_upper,
                symbol=sym_upper,
                plan_id=plan_id,
                timeframe=timeframe,
                bar_time=bar_time,
                action_taken="HOLD",
                summary=f"AI 战术决策 HOLD（现价 {current_price:.{p_dec}f}）",
                details={"reason": ai_result.get("reason")},
            )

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
                return await self._log_patrol(
                    account_id=acct_upper,
                    symbol=sym_upper,
                    plan_id=plan_id,
                    timeframe=timeframe,
                    bar_time=bar_time,
                    action_taken="no_pending_to_cancel",
                    summary="AI 要求撤单但无挂单可撤",
                    extra={"action": "HOLD", "reason": "no_pending_to_cancel"},
                )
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
            return await self._log_patrol(
                account_id=acct_upper,
                symbol=sym_upper,
                plan_id=plan_id,
                timeframe=timeframe,
                bar_time=bar_time,
                action_taken="CANCEL_PENDING",
                summary=f"AI 战术撤挂单 {cancel_targets}",
                details={"cancelled_tickets": cancel_targets},
                extra={"action": "CANCEL_PENDING", "cancelled_tickets": cancel_targets},
            )

        if ai_action not in ("MARKET_ORDER", "PENDING_ORDER"):
            return await self._log_patrol(
                account_id=acct_upper,
                symbol=sym_upper,
                plan_id=plan_id,
                timeframe=timeframe,
                bar_time=bar_time,
                action_taken=str(ai_action or "UNKNOWN"),
                summary=f"AI 返回无法识别的动作 {ai_action!r}",
            )

        if live_ai_pending_tickets:
            return await self._log_patrol(
                account_id=acct_upper,
                symbol=sym_upper,
                plan_id=plan_id,
                timeframe=timeframe,
                bar_time=bar_time,
                action_taken="blocked_existing_pending",
                summary=f"已有 AI 挂单 {sorted(live_ai_pending_tickets)}，不再重复挂",
                details={"pending_tickets": sorted(live_ai_pending_tickets)},
            )

        # ── 步骤 6：SL/TP 锁死 + 入场钳制 + 实时 R:R + 分布式锁原子 CAS ─────────
        if ai_direction != bias.upper():
            return await self._log_patrol(
                account_id=acct_upper,
                symbol=sym_upper,
                plan_id=plan_id,
                timeframe=timeframe,
                bar_time=bar_time,
                action_taken="direction_mismatch",
                summary=f"AI 方向 {ai_direction} 与剧本 {bias.upper()} 不一致",
                details={"ai_direction": ai_direction, "plan_bias": bias},
            )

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
                return await self._log_patrol(
                    account_id=acct_upper,
                    symbol=sym_upper,
                    plan_id=plan_id,
                    timeframe=timeframe,
                    bar_time=bar_time,
                    action_taken="order_type_not_allowed",
                    summary=f"剧本不允许 MARKET 下单（allowed={allowed_types}）",
                    details={"order_type": "MARKET", "allowed_order_types": allowed_types},
                )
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
                return await self._log_patrol(
                    account_id=acct_upper,
                    symbol=sym_upper,
                    plan_id=plan_id,
                    timeframe=timeframe,
                    bar_time=bar_time,
                    action_taken="order_type_not_allowed",
                    summary=f"挂单类型 {cmd_order_type} 不在剧本白名单（allowed={allowed_types}）",
                    details={"order_type": cmd_order_type, "allowed_order_types": allowed_types},
                )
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
                return await self._log_patrol(
                    account_id=acct_upper,
                    symbol=sym_upper,
                    plan_id=plan_id,
                    timeframe=timeframe,
                    bar_time=bar_time,
                    action_taken="order_price_invalid",
                    summary=geom_err,
                    details={
                        "order_type": cmd_order_type,
                        "entry": entry_ref,
                        "current_price": current_price,
                    },
                )

        sl = float(plan.get("stop_loss") or 0)
        tp1 = float(plan.get("take_profit_1") or 0)
        tp2 = float(plan.get("take_profit_2") or 0)
        rr_err = self._check_rr(bias, entry_ref, sl, tp1, tp2)
        if rr_err:
            return await self._log_patrol(
                account_id=acct_upper,
                symbol=sym_upper,
                plan_id=plan_id,
                timeframe=timeframe,
                bar_time=bar_time,
                action_taken="rr_rejected",
                summary=rr_err,
                details={"entry": entry_ref, "sl": sl, "tp1": tp1, "tp2": tp2},
            )

        async with self._state_manager.acquire_plan_lock(plan_id) as locked:
            if not locked:
                return await self._log_patrol(
                    account_id=acct_upper,
                    symbol=sym_upper,
                    plan_id=plan_id,
                    timeframe=timeframe,
                    bar_time=bar_time,
                    action_taken="locked",
                    summary="剧本分布式锁被占用，本次无法下发",
                )
            updated_plan = await self._state_manager.cas_increment_orders_placed(plan_id)
            if updated_plan is None:
                return await self._log_patrol(
                    account_id=acct_upper,
                    symbol=sym_upper,
                    plan_id=plan_id,
                    timeframe=timeframe,
                    bar_time=bar_time,
                    action_taken="quota_exhausted",
                    summary="CAS 配额抢占失败（并发已被其它巡检占用）",
                )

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
                order_cmd["expiration"] = await self._resolve_pending_expiration(account_id, plan)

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
                    f"entry={entry_ref:.{p_dec}f} SL={sl:.{p_dec}f} TP1={tp1:.{p_dec}f} TP2={tp2:.{p_dec}f}"
                ),
            }
        )
        # 下发成功也要落 patrol_logs（此前只有 strategy_memory_logs 一条，patrol_logs 永远为空）
        return await self._log_patrol(
            account_id=acct_upper,
            symbol=sym_upper,
            plan_id=plan_id,
            timeframe=timeframe,
            bar_time=bar_time,
            action_taken=f"dispatched_{cmd_order_type.lower()}",
            summary=(
                f"巡检下发 {cmd_order_type} {bias.upper()} entry={entry_ref:.{p_dec}f} "
                f"SL={sl:.{p_dec}f} TP1={tp1:.{p_dec}f} TP2={tp2:.{p_dec}f}"
            ),
            details={
                "command_id": order_cmd["command_id"],
                "order_type": cmd_order_type,
                "entry": entry_ref,
                "sl": sl,
                "tp1": tp1,
                "tp2": tp2,
            },
            extra={"action": ai_action, "command": order_cmd},
        )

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

    async def _broker_clock_offset(self, account_id: str) -> int:
        """券商服务器时间相对 UTC 的偏移（秒），取不到时返回 0。

        EA 的 OrderSend(expiration) 按 *券商服务器时间* 解释，而服务端内部一律用 UTC。
        XM 服务器实测 UTC+2，直接下发 UTC 时间戳会让挂单在"已过期"时刻挂出。
        """
        heartbeat = await self._store.get_heartbeat(account_id) or {}
        raw = str(heartbeat.get("server_time") or heartbeat.get("mt4_server_time") or "")
        return broker_clock_offset_seconds(raw)

    async def _resolve_pending_expiration(self, account_id: str, plan: dict[str, Any]) -> int:
        """把剧本 expires_at（UTC epoch）换算成 EA 侧期望的服务器时间戳。

        MT4/MT5 OrderSend(expiration) 按券商服务器时间解释；服务器若为 UTC+2，
        直接下发 UTC 值会让有效期凭空缩短 2 小时——巡检剧本只有 90 分钟有效期，
        于是挂单在"已过期"时刻被拒（2026-12-08 GOLDM# split_all_failed 实测）。
        """
        expires_at = int(plan.get("expires_at") or 0)
        if expires_at <= 0:
            return 0
        offset = await self._broker_clock_offset(account_id)
        # 至少保留 5 分钟余量，避免时钟抖动导致 EA 判过期
        min_valid = int(time.time()) + offset + 300
        return max(expires_at + offset, min_valid)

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
        plan_payload = _decode_json_dict(plan.get("plan_payload_json"))
        plan_ctx: dict[str, Any] = {
            "bias": plan.get("bias"),
            "entry_zone_low": plan.get("entry_zone_low"),
            "entry_zone_high": plan.get("entry_zone_high"),
            "allowed_order_types": _decode_json_list(plan.get("allowed_order_types")),
            "confidence": plan.get("confidence"),
        }
        conditions_text = str(plan_payload.get("conditions") or "").strip()
        summary_text = str(plan_payload.get("summary") or "").strip()
        if conditions_text:
            plan_ctx["conditions"] = conditions_text
        if summary_text:
            plan_ctx["summary"] = summary_text
        if plan_payload.get("gate_trigger_price"):
            plan_ctx["gate_trigger_price"] = float(plan_payload["gate_trigger_price"])
            plan_ctx["gate_trigger_mode"] = str(plan_payload.get("gate_trigger_mode") or "touch")
            plan_ctx["gate_triggered"] = bool(plan_payload.get("gate_triggered", False))

        sym_for_spread = str(plan.get("symbol") or "")
        spread_info = normalize_tick_spread(
            sym_for_spread,
            raw_spread_points=float(spread or 0.0),
        )
        context = {
            "symbol": sym_for_spread,
            "timeframe": timeframe,
            "plan": plan_ctx,
            "current_price": current_price,
            "spread": spread_info["spread_points"],
            "spread_points": spread_info["spread_points"],
            "spread_price": spread_info["spread_price"],
            "spread_unit": "points",
            "positions_count": len(positions),
            "pending_tickets": pending_tickets,
            "candlestick_signals": extract_patrol_candlestick_signals(recent_bars),
            "recent_bars": compact_bars,
        }
        system_prompt = load_patrol_tactical_prompt()
        opts = {
            "tools": [
                {
                    "name": "patrol_decision",
                    "description": "输出巡检战术决策（仅方向、挂单类型与入场价，不含风控点位）",
                    "parameters": PATROL_ACTION_SCHEMA,
                }
            ],
            "tool_choice": {"type": "function", "name": "patrol_decision"},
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
