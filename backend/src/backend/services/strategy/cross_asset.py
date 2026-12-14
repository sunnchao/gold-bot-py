"""跨品种联动、SMT 背离与全账户敞口感知服务（Phase 3.1）。

消除单品种孤岛复盘盲区：
- 自动汇总同一账户下其余活跃品种的最新价、近 24 根 H1 涨跌幅、RSI 与活跃战略剧本方向；
- 自动识别金银比与金银同向/背离（SMT Divergence）、美元直盘强弱一致性；
- 汇总全账户跨品种在途市价总持仓手数与净浮动盈亏。
"""

from __future__ import annotations

import asyncio
import math
from typing import Any

from backend.agents.config.symbol_profile import canonicalize_broker_symbol, get_symbol_profile
from backend.persistence.store import EaStore
from backend.services.strategy.htf_cache import load_bars_ascending
from backend.trading_core.indicators.index import rsi as _rsi

__all__ = ["build_cross_asset_context"]


def _is_market_order(pos: dict[str, Any]) -> bool:
    order_cls = str(pos.get("order_class") or pos.get("orderClass") or "").strip().lower()
    if order_cls == "pending":
        return False
    if order_cls == "market":
        return True
    ptype = str(pos.get("type") or "").strip().upper()
    return ptype in ("BUY", "SELL")


async def build_cross_asset_context(
    store: EaStore,
    account_id: str,
    focus_symbol: str,
) -> dict[str, Any]:
    """构建同账户跨品种共振/背离与总敞口摘要（0 LLM Token 计算）。"""
    focus_upper = focus_symbol.strip().upper()
    focus_canon = canonicalize_broker_symbol(focus_upper)
    all_symbols, all_positions, all_plans = await asyncio.gather(
        store.list_symbols(account_id),
        store.get_positions(account_id),
        store.list_strategy_plans(account_id, limit=40),
    )
    active_bias_by_sym: dict[str, str] = {}
    for p in all_plans:
        if str(p.get("status") or "").lower() == "active":
            p_sym = str(p.get("symbol") or "").strip().upper()
            if p_sym and p_sym not in active_bias_by_sym:
                active_bias_by_sym[p_sym] = str(p.get("bias") or "")

    market_positions = [p for p in all_positions if _is_market_order(p)]
    total_lots = round(sum(float(p.get("lots", 0) or 0) for p in market_positions), 2)
    total_floating_pnl = round(sum(float(p.get("profit", 0) or 0) for p in market_positions), 2)

    by_symbol_exposure: dict[str, dict[str, Any]] = {}
    for pos in market_positions:
        sym = str(pos.get("symbol") or "").strip().upper() or focus_upper
        entry = by_symbol_exposure.setdefault(sym, {"buy_lots": 0.0, "sell_lots": 0.0, "count": 0})
        lots = float(pos.get("lots", 0) or 0)
        if str(pos.get("type", "")).strip().upper() == "BUY":
            entry["buy_lots"] = round(entry["buy_lots"] + lots, 2)
        else:
            entry["sell_lots"] = round(entry["sell_lots"] + lots, 2)
        entry["count"] += 1

    peer_snapshots: list[dict[str, Any]] = []
    symbol_changes: dict[str, float] = {}

    # 采集焦点品种及最多 6 个同账户活跃兄弟品种的 H1 快照
    candidate_syms: list[str] = [focus_upper]
    for raw_s in all_symbols:
        s_up = raw_s.strip().upper()
        if s_up and s_up not in candidate_syms:
            candidate_syms.append(s_up)
        if len(candidate_syms) >= 7:
            break

    h1_batches = await asyncio.gather(
        *(load_bars_ascending(store, account_id, sym, "H1", limit=30) for sym in candidate_syms)
    )
    for sym, h1_bars in zip(candidate_syms, h1_batches, strict=True):
        canon = canonicalize_broker_symbol(sym)
        precision = get_symbol_profile(sym).pricePrecision
        closes = [float(b.get("close", 0) or 0) for b in h1_bars if float(b.get("close", 0) or 0) > 0]
        if len(closes) < 2:
            continue
        latest_close = round(closes[-1], precision)
        ref_idx = max(0, len(closes) - 25)
        ref_close = closes[ref_idx]
        pct_24h = round(((latest_close - ref_close) / ref_close) * 100.0, 2) if ref_close > 0 else 0.0
        symbol_changes[canon] = pct_24h
        raw_rsi = _rsi(closes, 14)[-1] if len(closes) >= 15 else None
        rsi_val = (
            round(float(raw_rsi), 1)
            if isinstance(raw_rsi, (int, float)) and math.isfinite(float(raw_rsi))
            else None
        )

        if sym != focus_upper:
            peer_snapshots.append(
                {
                    "symbol": sym,
                    "canonical": canon,
                    "price": latest_close,
                    "change_24h_pct": pct_24h,
                    "h1_rsi": rsi_val,
                    "active_plan_bias": active_bias_by_sym.get(sym),
                }
            )

    notes: list[str] = []
    # 1) 金银共振 / SMT 背离检测
    gold_chg = symbol_changes.get("XAUUSD") if "XAUUSD" in symbol_changes else symbol_changes.get("GOLD")
    silver_chg = symbol_changes.get("XAGUSD")
    if gold_chg is not None and silver_chg is not None:
        if (gold_chg > 0.25 and silver_chg < -0.25) or (gold_chg < -0.25 and silver_chg > 0.25):
            notes.append(
                f"贵金属 SMT 背离预警：黄金 24H {gold_chg:+.2f}% vs 白银 24H {silver_chg:+.2f}%"
                "（方向分化，谨防假突破）。"
            )
        elif abs(gold_chg) >= 0.3 and (gold_chg * silver_chg > 0):
            notes.append(
                f"贵金属同向共振：黄金 24H {gold_chg:+.2f}% / 白银 24H {silver_chg:+.2f}%。"
            )

    # 2) 非美直盘美元一致性检测
    non_usd_direct = [symbol_changes[k] for k in ("EURUSD", "GBPUSD", "AUDUSD", "NZDUSD") if k in symbol_changes]
    if len(non_usd_direct) >= 2:
        if all(c > 0.15 for c in non_usd_direct):
            notes.append("美元指数篮子偏弱（非美直盘同步走强）。")
        elif all(c < -0.15 for c in non_usd_direct):
            notes.append("美元指数篮子走强（非美直盘同步承压）。")

    return {
        "focus_symbol": focus_upper,
        "focus_canonical": focus_canon,
        "account_exposure": {
            "total_open_market_positions": len(market_positions),
            "total_lots": total_lots,
            "total_floating_profit": total_floating_pnl,
            "by_symbol": by_symbol_exposure,
        },
        "peers": peer_snapshots,
        "confluence_notes": notes,
    }
