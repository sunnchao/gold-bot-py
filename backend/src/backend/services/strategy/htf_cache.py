"""高周期纯代码结构刷新与候选结构槽位生成器（Spec §4.1 / §6.1）。

供 BarCloseRouter `htf_structure_refresh` 路由与战略层 `StrategicReviewService` 共用：
- 从 market_bars（按需按条数倒序切片并翻转为升序）读取多周期去重 K 线；
- 纯代码计算波浪摆动极值、缠论中枢边界、谐波形态 PRZ/失效位、Pivot/Swing 关键位；
- 输出带唯一 ID 的 `candidate_structures` 列表供战略层引用并经 validator 验真。
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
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

__all__ = [
    "HtfStructureRefreshService",
    "align_bars_to_close_boundary",
    "load_bars_ascending",
    "select_closed_bars_for_anchor",
]

_logger = logging.getLogger("goldbot.strategy.htf_cache")

_STRUCTURE_TFS = ("D1", "H4", "H1", "M30", "M15")
_TF_SECONDS: dict[str, int] = {
    "M1": 60,
    "M5": 300,
    "M15": 900,
    "M30": 1800,
    "H1": 3600,
    "H4": 14400,
    "D1": 86400,
}


def _bar_epoch_sec(bar: EaRecord) -> int:
    raw = bar.get("bar_time", bar.get("time"))
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        val = int(raw)
        return val // 1000 if val > 10_000_000_000 else val
    if isinstance(raw, str) and raw.strip().isdigit():
        val = int(raw.strip())
        return val // 1000 if val > 10_000_000_000 else val
    return 0


def compute_close_end_ts(trigger_timeframe: str, bar_time: str | int) -> int:
    """由触发周期与已收盘 K 线开盘时间戳计算真实收盘截止时刻（秒）。"""
    tf_sec = _TF_SECONDS.get(trigger_timeframe.strip().upper(), 0)
    if tf_sec <= 0:
        return 0
    try:
        raw_val = int(str(bar_time).strip())
    except (TypeError, ValueError):
        return 0
    if raw_val <= 0:
        return 0
    if raw_val > 10_000_000_000:
        raw_val //= 1000
    return raw_val + tf_sec


def align_bars_to_close_boundary(
    bars: list[dict[str, Any]],
    timeframe: str,
    *,
    trigger_timeframe: str,
    close_end_ts: int,
) -> list[dict[str, Any]]:
    """对齐多周期 K 线至触发收盘边界：
    - 同周期/下级周期（tf <= trigger_tf）：剔除 `bar_time >= close_end_ts` 的刚开盘 1 秒新芽线（shift=0），
      100% 保留截至最新收盘时刻（如最近走完的 1 小时）的完整数据；
    - 上级周期（tf > trigger_tf，如 H1 收盘时的 H4/D1）：保留 `bar_time < close_end_ts` 的当根形成中 K 线，
      确保日内/当前 4h 已走出的最新行情与高低极值不丢失（仅剔除恰好在整点刚跳出的未来新芽线）。
    """
    if not bars or close_end_ts <= 0:
        return bars
    first_ts = _bar_epoch_sec(bars[0])
    last_ts = _bar_epoch_sec(bars[-1])
    # 若测试合成数据的时间轴与 bar_time 不在同一纪元区间，不做误裁剪
    if first_ts <= 0 or last_ts <= 0 or first_ts >= close_end_ts:
        return bars
    trimmed = [b for b in bars if 0 < _bar_epoch_sec(b) < close_end_ts]
    return trimmed if len(trimmed) >= 2 else bars


def select_closed_bars_for_anchor(
    bars: list[dict[str, Any]],
    timeframe: str,
    *,
    close_end_ts: int,
) -> list[dict[str, Any]]:
    """选取已完整收盘的 K 线序列用于 Pivot 等静态基准锚计算（防止盘中未走完的 D1/H4 K 线引发每小时失锚撤单）。"""
    if len(bars) < 2:
        return bars
    tf_sec = _TF_SECONDS.get(timeframe.strip().upper(), 0)
    if close_end_ts > 0 and tf_sec > 0:
        first_ts = _bar_epoch_sec(bars[0])
        if 0 < first_ts < close_end_ts:
            closed = [b for b in bars if 0 < _bar_epoch_sec(b) + tf_sec <= close_end_ts]
            if closed:
                return closed
    return bars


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

    async def get_or_refresh_context(
        self,
        account_id: str,
        symbol: str,
        *,
        trigger_timeframe: str = "H1",
        bar_time: str = "",
    ) -> dict[str, Any]:
        close_end_ts = compute_close_end_ts(trigger_timeframe, bar_time)
        cached = self.get_cached(account_id, symbol)
        if (
            cached is not None
            and close_end_ts > 0
            and cached.get("close_end_ts") == close_end_ts
            and cached.get("trigger_timeframe") == trigger_timeframe.strip().upper()
        ):
            return cached
        return await self.refresh_structure(
            account_id,
            symbol,
            trigger_timeframe=trigger_timeframe,
            bar_time=bar_time,
        )

    async def refresh_structure(
        self,
        account_id: str,
        symbol: str,
        trigger_timeframe: str = "H4",
        bar_time: str = "",
    ) -> dict[str, Any]:
        account_key = account_id.strip().upper()
        symbol_key = symbol.strip().upper()
        trigger_tf = trigger_timeframe.strip().upper() or "H1"
        close_end_ts = compute_close_end_ts(trigger_tf, bar_time)
        sym_precision = get_symbol_profile(symbol_key).pricePrecision

        bars_by_tf: dict[str, list[dict[str, Any]]] = {}
        closed_bars_by_tf: dict[str, list[dict[str, Any]]] = {}
        indicators_by_tf: dict[str, dict[str, Any]] = {}
        raw_tf_batches = await asyncio.gather(
            *(
                load_bars_ascending(self._store, account_id, symbol_key, tf, limit=300)
                for tf in _STRUCTURE_TFS
            )
        )
        for tf, raw_tf_bars in zip(_STRUCTURE_TFS, raw_tf_batches, strict=True):
            tf_bars = align_bars_to_close_boundary(
                raw_tf_bars,
                tf,
                trigger_timeframe=trigger_tf,
                close_end_ts=close_end_ts,
            )
            closed_tf_bars = select_closed_bars_for_anchor(
                tf_bars,
                tf,
                close_end_ts=close_end_ts,
            )
            bars_by_tf[tf] = tf_bars
            closed_bars_by_tf[tf] = closed_tf_bars
            if tf_bars:
                indicators_by_tf[tf] = _extract_indicator_summary(
                    tf_bars,
                    closed_anchor_bars=closed_tf_bars,
                    price_precision=sym_precision,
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

            # 4) 局部摆动点 & Pivot 点位（Pivot 严格取已完整收盘 K 线，避免盘中 H4/D1 未走完引发每小时失锚撤单）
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

            closed_tf_bars = closed_bars_by_tf.get(tf) or tf_bars
            closed_anchor_data = _to_bar_data(closed_tf_bars[-5:])
            pivot = calculate_pivot_points(closed_anchor_data)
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
                                "description": f"{tf} 已收盘基准 Pivot {label} @ {p_rounded}",
                            }
                        )

            # 当 D1 / H4 当前周期仍在形成中（len(tf_bars) > len(closed_tf_bars)），
            # 额外暴露截至最新一小时的日内/当根实时高低极值
            if tf in ("D1", "H4") and len(tf_bars) > len(closed_tf_bars):
                forming_bar = tf_bars[-1]
                intraday_high = round(_safe_float(forming_bar.get("high")), sym_precision)
                intraday_low = round(_safe_float(forming_bar.get("low")), sym_precision)
                if intraday_high > 0:
                    candidate_structures.append(
                        {
                            "id": f"{tf}_INTRADAY_HIGH",
                            "timeframe": tf,
                            "kind": "intraday_extreme_high",
                            "price": intraday_high,
                            "description": f"{tf} 当期已走出实时高点 @ {intraday_high}",
                        }
                    )
                if intraday_low > 0:
                    candidate_structures.append(
                        {
                            "id": f"{tf}_INTRADAY_LOW",
                            "timeframe": tf,
                            "kind": "intraday_extreme_low",
                            "price": intraday_low,
                            "description": f"{tf} 当期已走出实时低点 @ {intraday_low}",
                        }
                    )

        snapshot: dict[str, Any] = {
            "account_id": account_id,
            "symbol": symbol_key,
            "trigger_timeframe": trigger_tf,
            "bar_time": bar_time,
            "close_end_ts": close_end_ts,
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


def _finite_round(value: Any, ndigits: int) -> float | None:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return round(f, ndigits) if math.isfinite(f) else None


def _extract_indicator_summary(
    bars: list[EaRecord],
    *,
    closed_anchor_bars: list[EaRecord] | None = None,
    price_precision: int | None = None,
) -> dict[str, Any]:
    """提取最新一根 K 线的指标摘要；按品种动态保留小数精度并严防 NaN/Inf 导致 JSON 序列化 500。"""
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
            raw_v = latest_bar[field]
            if isinstance(raw_v, (int, float)) and not isinstance(raw_v, bool):
                if math.isfinite(float(raw_v)):
                    summary[field] = raw_v
            else:
                summary[field] = raw_v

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

    def _put_if_finite(key: str, val: Any, dec: int) -> None:
        if key in summary:
            return
        r = _finite_round(val, dec)
        if r is not None:
            summary[key] = r

    try:
        for period, key in ((20, "ema20"), (50, "ema50"), (200, "ema200")):
            if key not in summary and len(closes) >= period:
                _put_if_finite(key, _ema(closes, period)[-1], price_dec)
        if "rsi" not in summary and len(closes) >= 15:
            rsi_val = _rsi(closes, 14)[-1]
            # 单边全涨/全跌 14 根时部分实现可能出 NaN，按金融定义收敛为 100 / 0 或忽略 NaN
            if isinstance(rsi_val, float) and math.isnan(rsi_val):
                diffs = [closes[i] - closes[i - 1] for i in range(len(closes) - 14, len(closes))]
                if all(d >= 0 for d in diffs) and any(d > 0 for d in diffs):
                    rsi_val = 100.0
                elif all(d <= 0 for d in diffs) and any(d < 0 for d in diffs):
                    rsi_val = 0.0
            _put_if_finite("rsi", rsi_val, 2)
        if "atr" not in summary and len(closes) >= 15:
            _put_if_finite("atr", _atr(highs, lows, closes, 14)[-1], osc_dec)
        if "adx" not in summary and len(closes) >= 29:
            _put_if_finite("adx", _adx(highs, lows, closes, 14)[-1], 2)
        if "macd" not in summary and len(closes) >= 35:
            macd_pack = _macd(closes)
            _put_if_finite("macd", macd_pack["macd"][-1], osc_dec)
            _put_if_finite("macd_signal", macd_pack["signal"][-1], osc_dec)
            _put_if_finite("macd_hist", macd_pack["histogram"][-1], osc_dec)
        if "bb_upper" not in summary and len(closes) >= 20:
            bb = _bollinger(closes, 20, 2.0)
            _put_if_finite("bb_upper", bb["upper"][-1], price_dec)
            _put_if_finite("bb_middle", bb["mid"][-1], price_dec)
            _put_if_finite("bb_lower", bb["lower"][-1], price_dec)

        # 补齐已收盘基准 Pivot（pp/r1/r2/s1/s2）与近期波段 Fib（fib_236..786），消除 Specialist null 输入
        anchor_src = closed_anchor_bars if closed_anchor_bars else bars
        pivot_obj = calculate_pivot_points(_to_bar_data(anchor_src[-3:]))
        if pivot_obj is not None:
            summary.setdefault("pp", round(pivot_obj.pivot, price_dec))
            summary.setdefault("r1", round(pivot_obj.r1, price_dec))
            summary.setdefault("r2", round(pivot_obj.r2, price_dec))
            summary.setdefault("s1", round(pivot_obj.s1, price_dec))
            summary.setdefault("s2", round(pivot_obj.s2, price_dec))

        window_highs = [h for h in highs[-60:] if h > 0]
        window_lows = [lw for lw in lows[-60:] if lw > 0]
        if window_highs and window_lows:
            hi = max(window_highs)
            lo = min(window_lows)
            span = hi - lo
            if span > 0:
                summary.setdefault("fib_236", round(hi - span * 0.236, price_dec))
                summary.setdefault("fib_382", round(hi - span * 0.382, price_dec))
                summary.setdefault("fib_500", round(hi - span * 0.500, price_dec))
                summary.setdefault("fib_618", round(hi - span * 0.618, price_dec))
                summary.setdefault("fib_786", round(hi - span * 0.786, price_dec))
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
