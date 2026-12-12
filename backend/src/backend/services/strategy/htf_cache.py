"""高周期纯代码结构刷新与候选结构槽位生成器（Spec §4.1 / §6.1）。

供 BarCloseRouter `htf_structure_refresh` 路由与战略层 `StrategicReviewService` 共用：
- 从 market_bars（按需按条数倒序切片并翻转为升序）读取多周期去重 K 线；
- 纯代码计算波浪摆动极值、缠论中枢边界、谐波形态 PRZ/失效位、Pivot/Swing 关键位；
- 输出带唯一 ID 的 `candidate_structures` 列表供战略层引用并经 validator 验真。
"""

from __future__ import annotations

import json
import logging
from typing import Any

from backend.agents.agents._support import analyze_chanlun, analyze_elliott_wave
from backend.agents.config.symbol_profile import get_symbol_profile
from backend.agents.tools.sr_calculator import calculate_pivot_points, calculate_swing_points
from backend.agents.types.goldbot import BarData
from backend.persistence.records import EaRecord
from backend.persistence.store import EaStore
from backend.trading_core.harmonic.detector import detect_forming_patterns, detect_patterns
from backend.trading_core.indicators.index import (
    adx as _adx,
)
from backend.trading_core.indicators.index import (
    atr as _atr,
)
from backend.trading_core.indicators.index import (
    bollinger as _bollinger,
)
from backend.trading_core.indicators.index import (
    ema as _ema,
)
from backend.trading_core.indicators.index import (
    macd as _macd,
)
from backend.trading_core.indicators.index import (
    rsi as _rsi,
)

__all__ = ["HtfStructureRefreshService", "load_bars_ascending"]

_logger = logging.getLogger("goldbot.strategy.htf_cache")

_STRUCTURE_TFS = ("D1", "H4", "H1", "M30", "M15")


async def load_bars_ascending(
    store: EaStore,
    account_id: str,
    symbol: str,
    timeframe: str,
    limit: int = 400,
) -> list[dict[str, Any]]:
    """读取指定周期 K 线并统一为 oldest -> newest 升序（展开 payload_json 指标）。"""
    market_bars = await store.get_market_bars(account_id, symbol, timeframe, limit=limit)
    if market_bars:
        asc: list[dict[str, Any]] = []
        for row in reversed(market_bars):
            item = dict(row)
            raw_payload = item.pop("payload_json", None)
            if isinstance(raw_payload, str) and raw_payload.strip():
                try:
                    extras = json.loads(raw_payload)
                    if isinstance(extras, dict):
                        for k, v in extras.items():
                            item.setdefault(k, v)
                except (TypeError, ValueError):
                    pass
            if "time" not in item and "bar_time" in item:
                item["time"] = item["bar_time"]
            asc.append(item)
        return asc

    snapshot_bars = await store.get_bars(account_id, symbol, timeframe)
    if not snapshot_bars:
        return []
    return [dict(b) for b in snapshot_bars[-limit:]]


def _to_bar_data(bars: list[dict[str, Any]]) -> list[BarData]:
    out: list[BarData] = []
    for bar in bars:
        try:
            out.append(
                BarData(
                    time=str(bar.get("time", bar.get("bar_time", ""))),
                    open=float(bar.get("open", 0) or 0),
                    high=float(bar.get("high", 0) or 0),
                    low=float(bar.get("low", 0) or 0),
                    close=float(bar.get("close", 0) or 0),
                    volume=float(bar.get("volume", 0) or 0),
                )
            )
        except (TypeError, ValueError):
            continue
    return out


class HtfStructureRefreshService:
    """纯代码高周期结构刷新器（零 LLM 调用）。"""

    def __init__(self, store: EaStore) -> None:
        self._store = store
        self._cache: dict[tuple[str, str], dict[str, Any]] = {}

    def get_cached(self, account_id: str, symbol: str) -> dict[str, Any] | None:
        return self._cache.get((account_id.strip().upper(), symbol.strip().upper()))

    async def get_or_refresh_context(self, account_id: str, symbol: str) -> dict[str, Any]:
        cached = self.get_cached(account_id, symbol)
        if cached is not None:
            return cached
        return await self.refresh_structure(account_id, symbol)

    async def refresh_structure(
        self,
        account_id: str,
        symbol: str,
        trigger_timeframe: str = "H4",
        bar_time: str = "",
    ) -> dict[str, Any]:
        account_key = account_id.strip().upper()
        symbol_key = symbol.strip().upper()
        sym_precision = get_symbol_profile(symbol_key).pricePrecision

        bars_by_tf: dict[str, list[dict[str, Any]]] = {}
        indicators_by_tf: dict[str, dict[str, Any]] = {}
        for tf in _STRUCTURE_TFS:
            tf_bars = await load_bars_ascending(self._store, account_id, symbol_key, tf, limit=300)
            bars_by_tf[tf] = tf_bars
            if tf_bars:
                indicators_by_tf[tf] = _extract_indicator_summary(
                    tf_bars, price_precision=sym_precision
                )

        wave_summary: dict[str, Any] = {}
        chanlun_summary: dict[str, Any] = {}
        harmonic_summary: dict[str, Any] = {}
        candidate_structures: list[dict[str, Any]] = []

        for tf in ("D1", "H4", "H1"):
            tf_bars = bars_by_tf.get(tf, [])
            if len(tf_bars) < 3:
                continue

            # 1) 推进波摆动极值（Elliott Wave）
            closes = [float(b.get("close", 0) or 0) for b in tf_bars if float(b.get("close", 0) or 0) > 0]
            if len(closes) >= 2:
                wave = analyze_elliott_wave(closes)
                swings = wave.get("swingPoints") or []
                wave_summary[tf] = {
                    "trend": (wave.get("validation") or {}).get("direction", "neutral"),
                    "confidence": wave.get("confidence", 0),
                    "recent_swings": swings[-4:],
                }
                high_idx = 0
                low_idx = 0
                for pt in reversed(swings[-6:]):
                    price = _safe_float(pt.get("price"))
                    if price <= 0:
                        continue
                    kind = str(pt.get("type", "")).lower()
                    if kind == "high":
                        high_idx += 1
                        candidate_structures.append(
                            {
                                "id": f"{tf}_WAVE_HIGH_{high_idx}",
                                "timeframe": tf,
                                "kind": "wave_swing_high",
                                "price": price,
                                "description": f"{tf} 波浪摆动高点 @ {price}",
                            }
                        )
                    elif kind == "low":
                        low_idx += 1
                        candidate_structures.append(
                            {
                                "id": f"{tf}_WAVE_LOW_{low_idx}",
                                "timeframe": tf,
                                "kind": "wave_swing_low",
                                "price": price,
                                "description": f"{tf} 波浪摆动低点 @ {price}",
                            }
                        )

            # 2) 缠论中枢边界
            chan_input = [
                {
                    "index": i,
                    "open": float(b.get("open", 0) or 0),
                    "high": float(b.get("high", 0) or 0),
                    "low": float(b.get("low", 0) or 0),
                    "close": float(b.get("close", 0) or 0),
                }
                for i, b in enumerate(tf_bars[-200:])
            ]
            chan = analyze_chanlun(chan_input)
            hubs = chan.get("hubs") or []
            chanlun_summary[tf] = {
                "hub_count": len(hubs),
                "latest_hub": hubs[-1] if hubs else None,
            }
            for h_idx, hub in enumerate(hubs[-2:], start=1):
                for edge_name, key in (("ZG", "zg"), ("ZD", "zd"), ("GG", "gg"), ("DD", "dd")):
                    val = _safe_float(hub.get(key))
                    if val > 0:
                        candidate_structures.append(
                            {
                                "id": f"{tf}_HUB_{edge_name}_{h_idx}",
                                "timeframe": tf,
                                "kind": f"chanlun_hub_{key}",
                                "price": val,
                                "description": f"{tf} 缠论中枢{edge_name} @ {val}",
                            }
                        )

            # 3) 谐波形态 PRZ 与失效位（含已完成与待形成提示）
            harmonic_bars = [
                {
                    "open": float(b.get("open", 0) or 0),
                    "high": float(b.get("high", 0) or 0),
                    "low": float(b.get("low", 0) or 0),
                    "close": float(b.get("close", 0) or 0),
                }
                for b in tf_bars[-250:]
            ]
            patterns = detect_patterns(harmonic_bars[-150:], tf)
            forming_patterns = detect_forming_patterns(harmonic_bars, tf, max_patterns=3)
            harmonic_summary[tf] = {
                "completed": patterns[:2],
                "forming": [
                    {
                        "type": fp["type"],
                        "direction": fp["direction"],
                        "stage": fp["stage"],
                        "cConfirmed": fp["cConfirmed"],
                        "przLow": fp["przLow"],
                        "przHigh": fp["przHigh"],
                        "distancePct": fp["distancePct"],
                        "score": fp["score"],
                    }
                    for fp in forming_patterns
                ],
            }
            for p_idx, pat in enumerate(patterns[:2], start=1):
                sl_val = _safe_float(pat.get("stopLoss"))
                if sl_val > 0:
                    candidate_structures.append(
                        {
                            "id": f"{tf}_HARMONIC_SL_{p_idx}",
                            "timeframe": tf,
                            "kind": "harmonic_invalidation",
                            "price": sl_val,
                            "description": f"{tf} {pat.get('type', 'harmonic')} 失效位 @ {sl_val}",
                        }
                    )
                raw_targets = pat.get("takeProfits")
                if not raw_targets:
                    raw_targets = [pat.get("target1"), pat.get("target2")]
                for tp_idx, tp_val in enumerate(raw_targets or [], start=1):
                    tp_price = _safe_float(tp_val)
                    if tp_price > 0:
                        candidate_structures.append(
                            {
                                "id": f"{tf}_HARMONIC_TP{tp_idx}_{p_idx}",
                                "timeframe": tf,
                                "kind": "harmonic_target",
                                "price": tp_price,
                                "description": f"{tf} {pat.get('type', 'harmonic')} 目标{tp_idx} @ {tp_price}",
                            }
                        )

            # 4) 局部摆动点 & Pivot 点位
            bar_data = _to_bar_data(tf_bars[-120:])
            swings_sr = calculate_swing_points(bar_data, lookback=10)
            for idx, pt in enumerate(swings_sr.highs[-2:], start=1):
                if pt.price > 0:
                    candidate_structures.append(
                        {
                            "id": f"{tf}_SWING_HIGH_{idx}",
                            "timeframe": tf,
                            "kind": "sr_swing_high",
                            "price": pt.price,
                            "description": f"{tf} 结构摆动高点 @ {pt.price}",
                        }
                    )
            for idx, pt in enumerate(swings_sr.lows[-2:], start=1):
                if pt.price > 0:
                    candidate_structures.append(
                        {
                            "id": f"{tf}_SWING_LOW_{idx}",
                            "timeframe": tf,
                            "kind": "sr_swing_low",
                            "price": pt.price,
                            "description": f"{tf} 结构摆动低点 @ {pt.price}",
                        }
                    )
            pivot = calculate_pivot_points(bar_data)
            if pivot is not None:
                for label, p_val in (
                    ("PP", pivot.pivot),
                    ("R1", pivot.r1),
                    ("R2", pivot.r2),
                    ("S1", pivot.s1),
                    ("S2", pivot.s2),
                ):
                    if p_val > 0:
                        p_rounded = round(p_val, sym_precision)
                        candidate_structures.append(
                            {
                                "id": f"{tf}_PIVOT_{label}",
                                "timeframe": tf,
                                "kind": "pivot",
                                "price": p_rounded,
                                "description": f"{tf} Pivot {label} @ {p_rounded}",
                            }
                        )

        snapshot: dict[str, Any] = {
            "account_id": account_id,
            "symbol": symbol_key,
            "trigger_timeframe": trigger_timeframe.strip().upper(),
            "bar_time": bar_time,
            "indicators": indicators_by_tf,
            "wave": wave_summary,
            "chanlun": chanlun_summary,
            "harmonic": harmonic_summary,
            "tested_key_levels": _build_tested_levels(candidate_structures, bars_by_tf),
            "candidate_structures": candidate_structures,
        }
        self._cache[(account_key, symbol_key)] = snapshot
        _logger.debug(
            "HTF structure refreshed account=%s symbol=%s candidates=%d",
            account_id,
            symbol_key,
            len(candidate_structures),
        )
        return snapshot


def _infer_price_decimals(ref_price: float) -> int:
    val = abs(ref_price)
    if val >= 100:
        return 2
    if val >= 10:
        return 3
    return 5


def _extract_indicator_summary(
    bars: list[EaRecord], *, price_precision: int | None = None
) -> dict[str, Any]:
    """提取最新一根 K 线的指标摘要；按品种动态保留小数精度（兼容 5 位外汇直盘、3 位日元/白银、2 位黄金/股指）。"""
    if not bars:
        return {}
    latest_bar = bars[-1]
    fields = (
        "open",
        "high",
        "low",
        "close",
        "ema20",
        "ema50",
        "ema200",
        "rsi",
        "adx",
        "atr",
        "macd",
        "macd_signal",
        "macd_hist",
        "bb_upper",
        "bb_middle",
        "bb_lower",
    )
    summary: dict[str, Any] = {}
    for field in fields:
        if field in latest_bar and latest_bar[field] is not None:
            summary[field] = latest_bar[field]

    closes = [float(b.get("close", 0) or 0) for b in bars]
    highs = [float(b.get("high", 0) or 0) for b in bars]
    lows = [float(b.get("low", 0) or 0) for b in bars]
    if len(closes) < 2 or any(c <= 0 for c in closes[-2:]):
        return summary

    price_dec = (
        int(price_precision)
        if price_precision is not None and price_precision >= 0
        else _infer_price_decimals(closes[-1])
    )
    osc_dec = max(3, price_dec)

    try:
        for period, key in ((20, "ema20"), (50, "ema50"), (200, "ema200")):
            if key not in summary and len(closes) >= period:
                summary[key] = round(_ema(closes, period)[-1], price_dec)
        if "rsi" not in summary and len(closes) >= 15:
            summary["rsi"] = round(_rsi(closes, 14)[-1], 2)
        if "atr" not in summary and len(closes) >= 15:
            summary["atr"] = round(_atr(highs, lows, closes, 14)[-1], osc_dec)
        if "adx" not in summary and len(closes) >= 29:
            summary["adx"] = round(_adx(highs, lows, closes, 14)[-1], 2)
        if "macd" not in summary and len(closes) >= 35:
            macd_pack = _macd(closes)
            summary["macd"] = round(macd_pack["macd"][-1], osc_dec)
            summary["macd_signal"] = round(macd_pack["signal"][-1], osc_dec)
            summary["macd_hist"] = round(macd_pack["histogram"][-1], osc_dec)
        if "bb_upper" not in summary and len(closes) >= 20:
            bb = _bollinger(closes, 20, 2.0)
            summary["bb_upper"] = round(bb["upper"][-1], price_dec)
            summary["bb_middle"] = round(bb["mid"][-1], price_dec)
            summary["bb_lower"] = round(bb["lower"][-1], price_dec)
    except (IndexError, ValueError, ZeroDivisionError) as exc:  # 指标计算失败不应中断结构刷新
        _logger.warning("indicator computation failed: %s", exc)
    return summary


def _build_tested_levels(
    candidates: list[dict[str, Any]],
    bars_by_tf: dict[str, list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    h1_bars = bars_by_tf.get("H1") or []
    recent = h1_bars[-60:]
    tested: list[dict[str, Any]] = []
    for item in candidates[:20]:
        price = _safe_float(item.get("price"))
        if price <= 0 or not recent:
            continue
        tol = max(price * 0.001, 1e-5)
        touches = sum(
            1
            for bar in recent
            if _safe_float(bar.get("low")) - tol <= price <= _safe_float(bar.get("high")) + tol
        )
        tested.append({"id": item["id"], "price": price, "touches": touches, "timeframe": item["timeframe"]})
    return tested


def _safe_float(value: Any) -> float:
    try:
        if value is None or isinstance(value, bool):
            return 0.0
        return float(value)
    except (TypeError, ValueError):
        return 0.0
