"""多分辨率筹码分布（Volume Profile）与双向阶梯闯关推演（Step-Ladder）确定性算法模块。

全部使用 EA 实时上报的本地 K 线（M5 / M15 / H1 / H4 OHLC + MT5 Tick Volume），零外部数据源依赖、零基差漂移：
1. `compute_volume_profile`：
   - 按品种波动跨度自适应对齐可读价格分桶（黄金自动对齐 $1~$2.5，白银 $0.05，纳指 $20 等）；
   - 实体权重 65% + 全振幅 35% 分配每根 K 线 Tick Volume，精准刻画横盘密集箱体与长影线真空区；
   - 输出全局 POC、70% 价值区（VAL ~ VAH）、局部高成交量筹码峰（HVNs）与断崖低成交量真空带（LVNs）。
2. `build_step_ladder`：
   - 提取大波段极值回撤位（0.236 / 0.382 / 0.5 / 0.618 / 0.707 / 0.786 / 0.886）与近期正反双向 N 字推进结构；
   - 计算一浪直接扩展与二浪锚点 N 字扩展（0.618 / 1.0 AB=CD / 1.272 / 1.382 / 1.618 / 2.0）；
   - 融合筹码断崖关口（VAH/VAL/LVN 入口）、SMC 未缓解 OB / 未回补 FVG 与斐波那契簇，
     生成向上/向下最多三级条件闯关阶梯（`gatePrice` → `[zoneLow, zoneHigh]`）、
     中途折返预警区（`pullbackAlertZone`）与走满目标区（`fullTargetZone`）。
"""

from __future__ import annotations

import math
from typing import Any, TypedDict

from backend.trading_core.smc.detector import (
    detect_fvgs,
    detect_order_blocks,
    determine_trend_direction,
    find_swing_points,
)

__all__ = [
    "StepLadderBar",
    "build_step_ladder",
    "compute_volume_profile",
]

_NICE_STEPS: tuple[float, ...] = (
    0.00005,
    0.0001,
    0.0002,
    0.0005,
    0.001,
    0.002,
    0.005,
    0.01,
    0.02,
    0.05,
    0.1,
    0.2,
    0.25,
    0.5,
    1.0,
    2.0,
    2.5,
    5.0,
    10.0,
    20.0,
    25.0,
    50.0,
    100.0,
    200.0,
    250.0,
    500.0,
)

_MACRO_RETRACE_RATIOS: tuple[float, ...] = (0.236, 0.382, 0.5, 0.618, 0.707, 0.786, 0.886)
_NWAVE_EXT_RATIOS: tuple[float, ...] = (0.618, 1.0, 1.272, 1.382, 1.414, 1.618, 2.0)
_WAVE1_EXT_RATIOS: tuple[float, ...] = (1.13, 1.272, 1.382, 1.618, 2.0)


class StepLadderBar(TypedDict, total=False):
    time: str | int
    open: float
    high: float
    low: float
    close: float
    volume: float


def _safe_float(value: Any) -> float:
    try:
        if value is None or isinstance(value, bool):
            return 0.0
        val = float(value)
        return val if math.isfinite(val) else 0.0
    except (TypeError, ValueError):
        return 0.0


def _price_decimals(ref_price: float, explicit_precision: int | None = None) -> int:
    if explicit_precision is not None and explicit_precision >= 0:
        return int(explicit_precision)
    ref = abs(ref_price)
    if ref >= 500:
        return 2
    if ref >= 10:
        return 3
    return 5


def _round_p(value: float, ref_price: float, explicit_precision: int | None = None) -> float:
    return round(float(value), _price_decimals(ref_price, explicit_precision))


def _resolve_bin_size(min_low: float, max_high: float, target_bins: int = 60) -> float:
    span = max(0.0, max_high - min_low)
    if span <= 0:
        base = max(abs(max_high) * 0.001, 0.01)
        return min(_NICE_STEPS, key=lambda s: abs(s - base))
    raw = span / max(16, int(target_bins))
    for step in _NICE_STEPS:
        if step >= raw:
            return step
    return _NICE_STEPS[-1]


def _normalize_bars(raw_bars: list[dict[str, Any]]) -> list[dict[str, float]]:
    out: list[dict[str, float]] = []
    for item in raw_bars:
        h = _safe_float(item.get("high"))
        lo = _safe_float(item.get("low"))
        c = _safe_float(item.get("close"))
        o = _safe_float(item.get("open")) or c
        if h <= 0 or lo <= 0 or c <= 0 or h < lo:
            continue
        vol = _safe_float(item.get("volume"))
        out.append(
            {
                "open": o,
                "high": h,
                "low": lo,
                "close": c,
                "volume": vol if vol > 0 else 1.0,
            }
        )
    return out


def compute_volume_profile(
    raw_bars: list[dict[str, Any]],
    *,
    target_bins: int = 60,
    value_area_ratio: float = 0.70,
    price_precision: int | None = None,
) -> dict[str, Any]:
    """基于 EA 本地 K 线与 Tick Volume 计算筹码分布（POC / VAH / VAL / HVNs / LVNs）。"""
    bars = _normalize_bars(raw_bars)
    if not bars:
        return {
            "barCount": 0,
            "binSize": 0.0,
            "rangeLow": 0.0,
            "rangeHigh": 0.0,
            "poc": 0.0,
            "val": 0.0,
            "vah": 0.0,
            "hvns": [],
            "lvns": [],
        }

    min_low = min(b["low"] for b in bars)
    max_high = max(b["high"] for b in bars)
    ref_price = bars[-1]["close"]
    bin_size = _resolve_bin_size(min_low, max_high, target_bins=target_bins)

    base_idx = int(math.floor(min_low / bin_size))
    top_idx = int(math.floor(max_high / bin_size))
    n_bins = max(1, top_idx - base_idx + 1)
    hist = [0.0] * n_bins

    for bar in bars:
        vol = bar["volume"]
        lo_i = max(0, min(n_bins - 1, int(math.floor(bar["low"] / bin_size)) - base_idx))
        hi_i = max(lo_i, min(n_bins - 1, int(math.floor(bar["high"] / bin_size)) - base_idx))
        full_count = hi_i - lo_i + 1

        body_lo = min(bar["open"], bar["close"])
        body_hi = max(bar["open"], bar["close"])
        b_lo_i = max(lo_i, min(hi_i, int(math.floor(body_lo / bin_size)) - base_idx))
        b_hi_i = max(b_lo_i, min(hi_i, int(math.floor(body_hi / bin_size)) - base_idx))
        body_count = b_hi_i - b_lo_i + 1

        # 65% 权重分配在实体停留带，35% 分配在全振幅（兼顾成交密集实体与影线扫单）
        full_share = (vol * 0.35) / full_count
        body_share = (vol * 0.65) / body_count
        for idx in range(lo_i, hi_i + 1):
            hist[idx] += full_share
        for idx in range(b_lo_i, b_hi_i + 1):
            hist[idx] += body_share

    total_vol = sum(hist)
    if total_vol <= 0:
        total_vol = 1.0

    def _bin_low(i: int) -> float:
        return (base_idx + i) * bin_size

    def _bin_high(i: int) -> float:
        return (base_idx + i + 1) * bin_size

    def _bin_mid(i: int) -> float:
        return (base_idx + i + 0.5) * bin_size

    poc_i = max(range(n_bins), key=lambda i: hist[i])
    target_vol = total_vol * max(0.5, min(0.9, value_area_ratio))
    acc_vol = hist[poc_i]
    va_lo_i = poc_i
    va_hi_i = poc_i

    # 标准 CME/TradingView 双行扩展算法计算 70% 价值区 (VAL ~ VAH)
    while acc_vol < target_vol and (va_lo_i > 0 or va_hi_i < n_bins - 1):
        up_vol = (
            hist[va_hi_i + 1] + (hist[va_hi_i + 2] if va_hi_i + 2 < n_bins else 0.0)
            if va_hi_i + 1 < n_bins
            else -1.0
        )
        dn_vol = (
            hist[va_lo_i - 1] + (hist[va_lo_i - 2] if va_lo_i - 2 >= 0 else 0.0)
            if va_lo_i - 1 >= 0
            else -1.0
        )
        if up_vol >= dn_vol and va_hi_i + 1 < n_bins:
            step = min(2, n_bins - 1 - va_hi_i)
            for _ in range(step):
                va_hi_i += 1
                acc_vol += hist[va_hi_i]
                if acc_vol >= target_vol:
                    break
        elif va_lo_i - 1 >= 0:
            step = min(2, va_lo_i)
            for _ in range(step):
                va_lo_i -= 1
                acc_vol += hist[va_lo_i]
                if acc_vol >= target_vol:
                    break
        else:
            break

    # 三点平滑用于稳健提取局部筹码峰 (HVN) 与筹码断崖真空带 (LVN)
    if n_bins >= 3:
        smooth = [
            (hist[max(0, i - 1)] + 2.0 * hist[i] + hist[min(n_bins - 1, i + 1)]) / 4.0
            for i in range(n_bins)
        ]
    else:
        smooth = list(hist)

    mean_vol = sum(smooth) / n_bins
    peak_indices: list[int] = []
    for i in range(n_bins):
        left = smooth[i - 1] if i > 0 else -1.0
        right = smooth[i + 1] if i + 1 < n_bins else -1.0
        if smooth[i] >= left and smooth[i] >= right and smooth[i] >= mean_vol * 0.85:
            if peak_indices and i - peak_indices[-1] <= 2:
                if smooth[i] > smooth[peak_indices[-1]]:
                    peak_indices[-1] = i
            else:
                peak_indices.append(i)
    if not peak_indices:
        peak_indices = [poc_i]

    hvns: list[dict[str, Any]] = []
    for p_idx in peak_indices:
        peak_v = smooth[p_idx]
        cutoff = max(peak_v * 0.55, mean_vol * 0.70)
        l_i = p_idx
        r_i = p_idx
        while l_i > 0 and smooth[l_i - 1] >= cutoff:
            l_i -= 1
        while r_i + 1 < n_bins and smooth[r_i + 1] >= cutoff:
            r_i += 1
        cluster_vol = sum(hist[l_i : r_i + 1])
        local_poc_i = max(range(l_i, r_i + 1), key=lambda k: hist[k])
        entry = {
            "low": _round_p(_bin_low(l_i), ref_price),
            "high": _round_p(_bin_high(r_i), ref_price),
            "poc": _round_p(_bin_mid(local_poc_i), ref_price),
            "sharePct": round(cluster_vol / total_vol * 100.0, 2),
            "_l_i": l_i,
            "_r_i": r_i,
            "_peak_v": peak_v,
        }
        if hvns and l_i <= hvns[-1]["_r_i"] + 1:
            prev = hvns[-1]
            merged_l = min(prev["_l_i"], l_i)
            merged_r = max(prev["_r_i"], r_i)
            merged_poc_i = max(range(merged_l, merged_r + 1), key=lambda k: hist[k])
            merged_vol = sum(hist[merged_l : merged_r + 1])
            hvns[-1] = {
                "low": _round_p(_bin_low(merged_l), ref_price),
                "high": _round_p(_bin_high(merged_r), ref_price),
                "poc": _round_p(_bin_mid(merged_poc_i), ref_price),
                "sharePct": round(merged_vol / total_vol * 100.0, 2),
                "_l_i": merged_l,
                "_r_i": merged_r,
                "_peak_v": max(prev["_peak_v"], peak_v),
            }
        else:
            hvns.append(entry)

    # 提取相邻筹码峰之间的低成交量真空带 (LVNs) 与外侧真空区
    lvns: list[dict[str, Any]] = []
    for idx in range(len(hvns) - 1):
        left_hvn = hvns[idx]
        right_hvn = hvns[idx + 1]
        gap_l = left_hvn["_r_i"] + 1
        gap_r = right_hvn["_l_i"] - 1
        if gap_l > gap_r:
            continue
        valley_min = min(smooth[gap_l : gap_r + 1])
        adj_peak = min(left_hvn["_peak_v"], right_hvn["_peak_v"])
        drop_ratio = round(1.0 - (valley_min / adj_peak), 3) if adj_peak > 0 else 0.0
        if drop_ratio >= 0.25:
            lvns.append(
                {
                    "low": _round_p(_bin_low(gap_l), ref_price),
                    "high": _round_p(_bin_high(gap_r), ref_price),
                    "mid": _round_p((_bin_low(gap_l) + _bin_high(gap_r)) / 2.0, ref_price),
                    "dropRatio": drop_ratio,
                }
            )

    # 检查最高筹码峰上方或最低筹码峰下方的单边流动性真空带（如暴跌大阴线留下的上方真空区）
    if hvns:
        top_hvn = hvns[-1]
        if top_hvn["_r_i"] + 2 <= n_bins - 1:
            tail_vals = smooth[top_hvn["_r_i"] + 1 :]
            if tail_vals and (sum(tail_vals) / len(tail_vals)) <= top_hvn["_peak_v"] * 0.40:
                lvns.append(
                    {
                        "low": _round_p(_bin_low(top_hvn["_r_i"] + 1), ref_price),
                        "high": _round_p(_bin_high(n_bins - 1), ref_price),
                        "mid": _round_p((_bin_low(top_hvn["_r_i"] + 1) + _bin_high(n_bins - 1)) / 2.0, ref_price),
                        "dropRatio": round(
                            1.0 - ((sum(tail_vals) / len(tail_vals)) / max(top_hvn["_peak_v"], 1e-9)), 3
                        ),
                    }
                )
        bot_hvn = hvns[0]
        if bot_hvn["_l_i"] >= 2:
            head_vals = smooth[: bot_hvn["_l_i"]]
            if head_vals and (sum(head_vals) / len(head_vals)) <= bot_hvn["_peak_v"] * 0.40:
                lvns.insert(
                    0,
                    {
                        "low": _round_p(_bin_low(0), ref_price),
                        "high": _round_p(_bin_high(bot_hvn["_l_i"] - 1), ref_price),
                        "mid": _round_p((_bin_low(0) + _bin_high(bot_hvn["_l_i"] - 1)) / 2.0, ref_price),
                        "dropRatio": round(
                            1.0 - ((sum(head_vals) / len(head_vals)) / max(bot_hvn["_peak_v"], 1e-9)), 3
                        ),
                    },
                )

    clean_hvns = [
        {
            "low": _round_p(item["low"], ref_price, price_precision),
            "high": _round_p(item["high"], ref_price, price_precision),
            "poc": _round_p(item["poc"], ref_price, price_precision),
            "sharePct": item["sharePct"],
        }
        for item in sorted(hvns, key=lambda x: x["low"])
    ]
    clean_lvns = [
        {
            "low": _round_p(item["low"], ref_price, price_precision),
            "high": _round_p(item["high"], ref_price, price_precision),
            "mid": _round_p(item["mid"], ref_price, price_precision),
            "dropRatio": item["dropRatio"],
        }
        for item in lvns
    ]

    return {
        "barCount": len(bars),
        "binSize": bin_size,
        "rangeLow": _round_p(min_low, ref_price, price_precision),
        "rangeHigh": _round_p(max_high, ref_price, price_precision),
        "poc": _round_p(_bin_mid(poc_i), ref_price, price_precision),
        "val": _round_p(_bin_low(va_lo_i), ref_price, price_precision),
        "vah": _round_p(_bin_high(va_hi_i), ref_price, price_precision),
        "hvns": clean_hvns,
        "lvns": clean_lvns,
    }


def _extract_zigzag(bars: list[dict[str, float]], reversal_pct: float) -> list[dict[str, Any]]:
    """提取百分比转向 ZigZag 极值序列，用于锁定主浪 A→B 与二浪回踩锚点 C。"""
    if len(bars) < 3:
        return []
    pivots: list[dict[str, Any]] = []
    trend = 0  # 1 up, -1 down
    hi_p = bars[0]["high"]
    hi_i = 0
    lo_p = bars[0]["low"]
    lo_i = 0

    for idx in range(1, len(bars)):
        h = bars[idx]["high"]
        lo = bars[idx]["low"]
        if trend == 0:
            if h >= hi_p:
                hi_p, hi_i = h, idx
            if lo <= lo_p:
                lo_p, lo_i = lo, idx
            if lo_p > 0 and (hi_p - lo_p) / lo_p >= reversal_pct:
                if hi_i > lo_i:
                    pivots.append({"index": lo_i, "type": "low", "price": lo_p})
                    trend = 1
                else:
                    pivots.append({"index": hi_i, "type": "high", "price": hi_p})
                    trend = -1
        elif trend == 1:
            if h >= hi_p:
                hi_p, hi_i = h, idx
            elif hi_p > 0 and (hi_p - lo) / hi_p >= reversal_pct:
                pivots.append({"index": hi_i, "type": "high", "price": hi_p})
                trend = -1
                lo_p, lo_i = lo, idx
        else:
            if lo <= lo_p:
                lo_p, lo_i = lo, idx
            elif lo_p > 0 and (h - lo_p) / lo_p >= reversal_pct:
                pivots.append({"index": lo_i, "type": "low", "price": lo_p})
                trend = 1
                hi_p, hi_i = h, idx

    if trend == 1:
        pivots.append({"index": hi_i, "type": "high", "price": hi_p, "live": True})
    elif trend == -1:
        pivots.append({"index": lo_i, "type": "low", "price": lo_p, "live": True})
    return pivots


def _find_n_wave(
    bars: list[dict[str, float]],
    direction: str,
    current_price: float,
    price_precision: int | None = None,
) -> dict[str, Any] | None:
    """扫描最新有效的向上 N 字 (Low A -> High B -> Higher Low C) 或向下 N 字 (High A -> Low B -> Lower High C)。"""
    # 兼顾高波动贵金属/股指与低百分比波动外汇直盘（EURUSD/GBPUSD H1 一笔约 0.15%~0.4%）
    sample = bars[-60:]
    avg_rel = (
        sum((b["high"] - b["low"]) / b["close"] for b in sample if b["close"] > 0) / len(sample)
        if sample
        else 0.003
    )
    pct_grid = (
        (0.0025, 0.004, 0.0018, 0.006, 0.0012, 0.009)
        if avg_rel < 0.0020
        else (0.008, 0.012, 0.005, 0.018, 0.003)
    )
    for pct in pct_grid:
        pivots = _extract_zigzag(bars, pct)
        if len(pivots) < 3:
            continue
        # 从末端向前查找最近满足结构未被击穿的 A-B-C 三拐点
        for end_pos in range(len(pivots) - 1, 1, -1):
            a, b, c = pivots[end_pos - 2], pivots[end_pos - 1], pivots[end_pos]
            # 若最末点是同向推进中的实时极值（如 A-B-C-D），退一格取 A-B-C
            if direction == "up" and c["type"] == "high" and end_pos >= 3:
                a, b, c = pivots[end_pos - 3], pivots[end_pos - 2], pivots[end_pos - 1]
            elif direction == "down" and c["type"] == "low" and end_pos >= 3:
                a, b, c = pivots[end_pos - 3], pivots[end_pos - 2], pivots[end_pos - 1]

            if direction == "up":
                if not (a["type"] == "low" and b["type"] == "high" and c["type"] == "low"):
                    continue
                if not (a["price"] < c["price"] < b["price"] and current_price > a["price"]):
                    continue
                after_c = bars[int(c["index"]) :]
                min_after_c = min((x["low"] for x in after_c), default=c["price"])
                if min_after_c < a["price"]:
                    continue
                ab = b["price"] - a["price"]
                if ab <= 0:
                    continue
                retrace = round((b["price"] - c["price"]) / ab, 3)
                return {
                    "direction": "up",
                    "aPrice": _round_p(a["price"], current_price, price_precision),
                    "bPrice": _round_p(b["price"], current_price, price_precision),
                    "cPrice": _round_p(c["price"], current_price, price_precision),
                    "wave1Length": _round_p(ab, current_price, price_precision),
                    "wave2RetraceRatio": retrace,
                    "nProjections": {
                        f"{r:.3f}": _round_p(c["price"] + r * ab, current_price, price_precision)
                        for r in _NWAVE_EXT_RATIOS
                    },
                    "wave1Extensions": {
                        f"{r:.3f}": _round_p(a["price"] + r * ab, current_price, price_precision)
                        for r in _WAVE1_EXT_RATIOS
                    },
                }
            else:
                if not (a["type"] == "high" and b["type"] == "low" and c["type"] == "high"):
                    continue
                if not (b["price"] < c["price"] < a["price"] and current_price < a["price"]):
                    continue
                after_c = bars[int(c["index"]) :]
                max_after_c = max((x["high"] for x in after_c), default=c["price"])
                if max_after_c > a["price"]:
                    continue
                ab = a["price"] - b["price"]
                if ab <= 0:
                    continue
                retrace = round((c["price"] - b["price"]) / ab, 3)
                return {
                    "direction": "down",
                    "aPrice": _round_p(a["price"], current_price, price_precision),
                    "bPrice": _round_p(b["price"], current_price, price_precision),
                    "cPrice": _round_p(c["price"], current_price, price_precision),
                    "wave1Length": _round_p(ab, current_price, price_precision),
                    "wave2RetraceRatio": retrace,
                    "nProjections": {
                        f"{r:.3f}": _round_p(c["price"] - r * ab, current_price, price_precision)
                        for r in _NWAVE_EXT_RATIOS
                    },
                    "wave1Extensions": {
                        f"{r:.3f}": _round_p(a["price"] - r * ab, current_price, price_precision)
                        for r in _WAVE1_EXT_RATIOS
                    },
                }
    return None


def _cluster_levels(
    candidates: list[tuple[float, str]],
    *,
    merge_tol: float,
    ref_price: float,
    ascending: bool,
    price_precision: int | None = None,
) -> list[dict[str, Any]]:
    """将多维候选阻力/支撑按价格邻近度聚类为结构箱体区间 [zoneLow, zoneHigh]。"""
    if not candidates:
        return []
    ordered = sorted(candidates, key=lambda item: item[0])
    clusters: list[list[tuple[float, str]]] = []
    for price, tag in ordered:
        if not clusters:
            clusters.append([(price, tag)])
            continue
        prev_prices = [p for p, _ in clusters[-1]]
        center = sum(prev_prices) / len(prev_prices)
        if abs(price - prev_prices[-1]) <= merge_tol and abs(price - center) <= merge_tol * 1.4:
            clusters[-1].append((price, tag))
        else:
            clusters.append([(price, tag)])

    zones: list[dict[str, Any]] = []
    min_half_pad = merge_tol * 0.25
    for group in clusters:
        prices = [p for p, _ in group]
        tags = list(dict.fromkeys(t for _, t in group))
        lo = min(prices)
        hi = max(prices)
        if hi - lo < min_half_pad * 2:
            mid = (lo + hi) / 2.0
            lo = mid - min_half_pad
            hi = mid + min_half_pad
        zones.append(
            {
                "zoneLow": _round_p(lo, ref_price, price_precision),
                "zoneHigh": _round_p(hi, ref_price, price_precision),
                "mid": _round_p((lo + hi) / 2.0, ref_price, price_precision),
                "weight": len(tags),
                "confluences": tags,
            }
        )
    zones.sort(key=lambda z: z["mid"], reverse=not ascending)
    return zones


def _select_three_steps(
    zones: list[dict[str, Any]],
    *,
    current_price: float,
    direction: str,
    bin_size: float,
    tactical_vp: dict[str, Any],
    swing_vp: dict[str, Any],
    price_precision: int | None = None,
) -> list[dict[str, Any]]:
    """从按距离排序的候选共振带中筛选最多三级递进阶梯，并配对每级的触发关口 gatePrice。"""
    if not zones:
        return []

    # 若候选带超过 3 个，优先保留离现价最近的第 1 档 + 共振权重最高的后续递进档位
    if len(zones) <= 3:
        picked = list(zones)
    else:
        first = zones[0]
        rest = sorted(zones[1:], key=lambda z: (-z["weight"], abs(z["mid"] - current_price)))[:2]
        rest.sort(key=lambda z: z["mid"], reverse=(direction == "down"))
        picked = [first, *rest]

    # 收集所有筹码边界（VAH/VAL 与 LVN 入口）用于精确校准第 1 级闯关触发口
    vp_edges: list[float] = []
    for vp in (tactical_vp, swing_vp):
        for k in ("val", "vah"):
            v = _safe_float(vp.get(k))
            if v > 0:
                vp_edges.append(v)
        for hvn in vp.get("hvns") or []:
            vp_edges.extend([_safe_float(hvn.get("low")), _safe_float(hvn.get("high"))])
        for lvn in vp.get("lvns") or []:
            vp_edges.extend([_safe_float(lvn.get("low")), _safe_float(lvn.get("high"))])
    vp_edges = [p for p in vp_edges if p > 0]

    steps: list[dict[str, Any]] = []
    step_tick = max(bin_size * 0.5, 10 ** (-_price_decimals(current_price, price_precision)))
    for idx, z in enumerate(picked, start=1):
        if direction == "up":
            if idx == 1:
                between = [p for p in vp_edges if current_price - bin_size <= p <= z["zoneLow"]]
                gate = max(between) if between else max(current_price, z["zoneLow"] - bin_size * 1.5)
            else:
                prev_hi = steps[-1]["zoneHigh"]
                between = [p for p in vp_edges if prev_hi <= p <= z["zoneLow"]]
                gate = min(between) if between else min(z["zoneLow"], prev_hi + step_tick)
        else:
            if idx == 1:
                between = [p for p in vp_edges if z["zoneHigh"] <= p <= current_price + bin_size]
                gate = min(between) if between else min(current_price, z["zoneHigh"] + bin_size * 1.5)
            else:
                prev_lo = steps[-1]["zoneLow"]
                between = [p for p in vp_edges if z["zoneHigh"] <= p <= prev_lo]
                gate = max(between) if between else max(z["zoneHigh"], prev_lo - step_tick)

        steps.append(
            {
                "step": idx,
                "gatePrice": _round_p(gate, current_price, price_precision),
                "zoneLow": z["zoneLow"],
                "zoneHigh": z["zoneHigh"],
                "confluences": z["confluences"],
            }
        )
    return steps


def build_step_ladder(
    *,
    swing_bars: list[dict[str, Any]],
    tactical_bars: list[dict[str, Any]] | None = None,
    htf_bars: list[dict[str, Any]] | None = None,
    current_price: float | None = None,
    timeframe_label: str = "H1",
    price_precision: int | None = None,
) -> dict[str, Any]:
    """综合 EA 本地多周期 K 线构建筹码分布与正反双向三级条件闯关阶梯，并输出候选结构槽位。"""
    s_bars = _normalize_bars(swing_bars)
    t_bars = _normalize_bars(tactical_bars) if tactical_bars else s_bars[-160:]
    h_bars = _normalize_bars(htf_bars) if htf_bars else s_bars

    if len(s_bars) < 10:
        return {
            "ok": False,
            "error": "insufficient_bars_for_step_ladder",
            "tacticalVolumeProfile": None,
            "swingVolumeProfile": None,
            "upwardLadder": None,
            "downwardLadder": None,
            "structures": [],
        }

    ref_price = float(current_price) if (current_price and current_price > 0) else s_bars[-1]["close"]
    tf_tag = timeframe_label.strip().upper() or "H1"

    tactical_vp = compute_volume_profile(t_bars, target_bins=55, price_precision=price_precision)
    swing_vp = compute_volume_profile(s_bars, target_bins=65, price_precision=price_precision)
    bin_size = max(tactical_vp["binSize"] or 1e-5, 1e-5)
    # 按品种实际分桶步长自适应聚类带宽（兼容 5 位小数外汇直盘、日元交叉盘、贵金属与万点股指）
    merge_tol = bin_size * 2.2
    min_dist = bin_size * 0.6
    max_dist = max(abs(ref_price) * 0.065, bin_size * 90.0)

    # 大周期极值回撤网（宏观上涨段与近期主跌/主涨段）
    macro_hi = max(b["high"] for b in h_bars)
    macro_lo = min(b["low"] for b in h_bars)
    macro_hi_i = max(range(len(h_bars)), key=lambda i: h_bars[i]["high"])
    macro_lo_i = min(range(len(h_bars)), key=lambda i: h_bars[i]["low"])

    recent_hi = max(b["high"] for b in s_bars[-120:])
    recent_lo = min(b["low"] for b in s_bars[-120:])

    up_nwave = _find_n_wave(s_bars, "up", ref_price, price_precision=price_precision)
    dn_nwave = _find_n_wave(s_bars, "down", ref_price, price_precision=price_precision)

    # 提取 SMC 未缓解 OB / 未回补 FVG / 近期摆动高低点作为共振因子
    sw = find_swing_points(s_bars, 3, 3)
    td = determine_trend_direction(sw["swingHighs"], sw["swingLows"])
    sell_obs = [o for o in detect_order_blocks(s_bars, "SELL", 80, td) if o.get("valid")]
    buy_obs = [o for o in detect_order_blocks(s_bars, "BUY", 80, td) if o.get("valid")]
    fvgs = [g for g in detect_fvgs(s_bars, 80) if not g.get("filled")]

    up_candidates: list[tuple[float, str]] = []
    dn_candidates: list[tuple[float, str]] = []

    def _collect(price: float, tag: str) -> None:
        if price <= 0:
            return
        dist = abs(price - ref_price)
        if dist < min_dist or dist > max_dist:
            return
        if price > ref_price:
            up_candidates.append((price, tag))
        elif price < ref_price:
            dn_candidates.append((price, tag))

    # 1) 筹码峰 POC / VAH / VAL
    for prefix, vp in (("TAC_VP", tactical_vp), ("SWING_VP", swing_vp)):
        _collect(_safe_float(vp.get("poc")), f"{prefix}_POC")
        _collect(_safe_float(vp.get("vah")), f"{prefix}_VAH")
        _collect(_safe_float(vp.get("val")), f"{prefix}_VAL")
        for h_i, hvn in enumerate((vp.get("hvns") or [])[:5], start=1):
            _collect(_safe_float(hvn.get("poc")), f"{prefix}_HVN{h_i}_POC")
            _collect(_safe_float(hvn.get("high")), f"{prefix}_HVN{h_i}_HIGH")
            _collect(_safe_float(hvn.get("low")), f"{prefix}_HVN{h_i}_LOW")

    # 2) 大波段与近端波段斐波那契回撤位
    if macro_hi > macro_lo:
        span_m = macro_hi - macro_lo
        for r in _MACRO_RETRACE_RATIOS:
            # 若高点在后（大涨后回撤），向下测回撤；若低点在后（大跌后反弹），向上测回撤
            p_retrace = (macro_hi - span_m * r) if macro_hi_i >= macro_lo_i else (macro_lo + span_m * r)
            _collect(p_retrace, f"MACRO_FIB_{int(r * 1000):03d}")
    if recent_hi > recent_lo and (recent_hi != macro_hi or recent_lo != macro_lo):
        span_r = recent_hi - recent_lo
        for r in (0.382, 0.5, 0.618, 0.707, 0.786, 0.886):
            _collect(recent_lo + span_r * r, f"RECENT_DROP_FIB_{int(r * 1000):03d}")
            _collect(recent_hi - span_r * r, f"RECENT_RISE_FIB_{int(r * 1000):03d}")

    # 3) 正反双向 N 字扩展与一浪扩展
    if up_nwave:
        for r_key, val in up_nwave["nProjections"].items():
            _collect(val, f"UP_NWAVE_{r_key}")
        for r_key, val in up_nwave["wave1Extensions"].items():
            _collect(val, f"UP_W1_EXT_{r_key}")
    if dn_nwave:
        for r_key, val in dn_nwave["nProjections"].items():
            _collect(val, f"DN_NWAVE_{r_key}")
        for r_key, val in dn_nwave["wave1Extensions"].items():
            _collect(val, f"DN_W1_EXT_{r_key}")

    # 4) SMC 订单块 / FVG / 近期显著摆动极值
    for ob in sell_obs[-4:]:
        _collect(_safe_float(ob.get("low")), "SMC_SELL_OB_LOW")
        _collect(_safe_float(ob.get("high")), "SMC_SELL_OB_HIGH")
    for ob in buy_obs[-4:]:
        _collect(_safe_float(ob.get("high")), "SMC_BUY_OB_HIGH")
        _collect(_safe_float(ob.get("low")), "SMC_BUY_OB_LOW")
    for g in fvgs[-6:]:
        side = str(g.get("side", "")).upper()
        _collect(_safe_float(g.get("lowerBound")), f"SMC_{side}_FVG_LOW")
        _collect(_safe_float(g.get("upperBound")), f"SMC_{side}_FVG_HIGH")
    for sh in (sw.get("swingHighs") or [])[-6:]:
        _collect(_safe_float(sh.get("price")), "SWING_HIGH")
    for sl_pt in (sw.get("swingLows") or [])[-6:]:
        _collect(_safe_float(sl_pt.get("price")), "SWING_LOW")

    up_zones = _cluster_levels(
        up_candidates, merge_tol=merge_tol, ref_price=ref_price, ascending=True, price_precision=price_precision
    )
    dn_zones = _cluster_levels(
        dn_candidates, merge_tol=merge_tol, ref_price=ref_price, ascending=False, price_precision=price_precision
    )

    up_steps = _select_three_steps(
        up_zones,
        current_price=ref_price,
        direction="up",
        bin_size=bin_size,
        tactical_vp=tactical_vp,
        swing_vp=swing_vp,
        price_precision=price_precision,
    )
    dn_steps = _select_three_steps(
        dn_zones,
        current_price=ref_price,
        direction="down",
        bin_size=bin_size,
        tactical_vp=tactical_vp,
        swing_vp=swing_vp,
        price_precision=price_precision,
    )

    # 计算多头防守前提底线 (premisePrice) 与中途第 4 浪折返预警区 (pullbackAlertZone)
    recent_lows_below = [
        _safe_float(pt.get("price"))
        for pt in (sw.get("swingLows") or [])[-6:]
        if 0 < _safe_float(pt.get("price")) < ref_price
    ]
    up_premise = (
        up_nwave["cPrice"]
        if up_nwave
        else _round_p(max(recent_lows_below) if recent_lows_below else recent_lo, ref_price, price_precision)
    )

    recent_highs_above = [
        _safe_float(pt.get("price"))
        for pt in (sw.get("swingHighs") or [])[-6:]
        if _safe_float(pt.get("price")) > ref_price
    ]
    dn_premise = (
        dn_nwave["cPrice"]
        if dn_nwave
        else _round_p(min(recent_highs_above) if recent_highs_above else recent_hi, ref_price, price_precision)
    )

    up_pullback_alert: dict[str, Any] | None = None
    if len(up_steps) >= 2:
        final_up = up_steps[-1]
        alert_pts: list[float] = []
        if up_nwave:
            w1_1618 = _safe_float(up_nwave["wave1Extensions"].get("1.618"))
            if ref_price < w1_1618 < final_up["zoneLow"]:
                alert_pts.append(w1_1618)
        if recent_hi > recent_lo:
            r786 = recent_lo + (recent_hi - recent_lo) * 0.786
            if ref_price < r786 < final_up["zoneLow"]:
                alert_pts.append(r786)
        anchor = (
            sum(alert_pts) / len(alert_pts)
            if alert_pts
            else (up_steps[-2]["zoneHigh"] + final_up["zoneLow"]) / 2.0
        )
        half_w = bin_size * 2.0
        if anchor < final_up["zoneLow"]:
            up_pullback_alert = {
                "zoneLow": _round_p(anchor - half_w, ref_price, price_precision),
                "zoneHigh": _round_p(
                    min(final_up["zoneLow"] - bin_size * 0.5, anchor + half_w), ref_price, price_precision
                ),
                "continuationRule": (
                    f"未触及 {final_up['zoneLow']} 前出现的回落属中途洗盘（第4浪换手），"
                    f"只要回调不破防守前提 {up_premise}，不影响后续走满 {final_up['zoneLow']}-{final_up['zoneHigh']}"
                ),
            }
            if up_pullback_alert["zoneHigh"] <= up_pullback_alert["zoneLow"]:
                up_pullback_alert["zoneHigh"] = _round_p(
                    up_pullback_alert["zoneLow"] + bin_size, ref_price, price_precision
                )

    dn_bounce_alert: dict[str, Any] | None = None
    if len(dn_steps) >= 2:
        final_dn = dn_steps[-1]
        alert_pts_dn: list[float] = []
        if dn_nwave:
            w1_1618_dn = _safe_float(dn_nwave["wave1Extensions"].get("1.618"))
            if final_dn["zoneHigh"] < w1_1618_dn < ref_price:
                alert_pts_dn.append(w1_1618_dn)
        if recent_hi > recent_lo:
            r786_dn = recent_hi - (recent_hi - recent_lo) * 0.786
            if final_dn["zoneHigh"] < r786_dn < ref_price:
                alert_pts_dn.append(r786_dn)
        anchor_dn = (
            sum(alert_pts_dn) / len(alert_pts_dn)
            if alert_pts_dn
            else (dn_steps[-2]["zoneLow"] + final_dn["zoneHigh"]) / 2.0
        )
        half_w = bin_size * 2.0
        if anchor_dn > final_dn["zoneHigh"]:
            dn_bounce_alert = {
                "zoneLow": _round_p(
                    max(final_dn["zoneHigh"] + bin_size * 0.5, anchor_dn - half_w), ref_price, price_precision
                ),
                "zoneHigh": _round_p(anchor_dn + half_w, ref_price, price_precision),
                "continuationRule": (
                    f"未触及 {final_dn['zoneHigh']} 前出现的反弹属破位回抽确认（下跌第4子浪），"
                    f"只要反抽不破防守前提 {dn_premise}，"
                    f"不影响后续向下走满 {final_dn['zoneLow']}-{final_dn['zoneHigh']}"
                ),
            }
            if dn_bounce_alert["zoneHigh"] <= dn_bounce_alert["zoneLow"]:
                dn_bounce_alert["zoneLow"] = _round_p(
                    dn_bounce_alert["zoneHigh"] - bin_size, ref_price, price_precision
                )

    # 注册可被 validator.py 严格验真的结构槽位 ID
    structures: list[dict[str, Any]] = []

    def _reg(struct_id: str, kind: str, price: float, desc: str) -> None:
        p_val = _safe_float(price)
        if p_val > 0:
            structures.append(
                {
                    "id": struct_id,
                    "timeframe": tf_tag,
                    "kind": kind,
                    "price": p_val,
                    "description": f"{desc} @ {p_val}",
                }
            )

    _reg(f"{tf_tag}_TAC_VP_POC", "volume_profile_poc", tactical_vp["poc"], f"{tf_tag} 近端筹码峰核心 POC")
    _reg(f"{tf_tag}_TAC_VP_VAH", "volume_profile_vah", tactical_vp["vah"], f"{tf_tag} 近端70%价值区上沿 VAH")
    _reg(f"{tf_tag}_TAC_VP_VAL", "volume_profile_val", tactical_vp["val"], f"{tf_tag} 近端70%价值区下沿 VAL")
    _reg(f"{tf_tag}_SWING_VP_POC", "volume_profile_poc", swing_vp["poc"], f"{tf_tag} 波段筹码峰核心 POC")
    _reg(f"{tf_tag}_SWING_VP_VAH", "volume_profile_vah", swing_vp["vah"], f"{tf_tag} 波段70%价值区上沿 VAH")
    _reg(f"{tf_tag}_SWING_VP_VAL", "volume_profile_val", swing_vp["val"], f"{tf_tag} 波段70%价值区下沿 VAL")

    _reg(f"{tf_tag}_STEP_UP_PREMISE", "step_ladder_premise_low", up_premise, f"{tf_tag} 向上阶梯防守前提底线")
    for item in up_steps:
        k = item["step"]
        _reg(f"{tf_tag}_STEP_UP_GATE_{k}", "step_ladder_gate", item["gatePrice"], f"{tf_tag} 向上第{k}关触发口")
        _reg(f"{tf_tag}_STEP_UP_Z{k}_LOW", "step_ladder_zone_low", item["zoneLow"], f"{tf_tag} 向上第{k}目标区下沿")
        _reg(f"{tf_tag}_STEP_UP_Z{k}_HIGH", "step_ladder_zone_high", item["zoneHigh"], f"{tf_tag} 向上第{k}目标区上沿")
    if up_pullback_alert:
        _reg(
            f"{tf_tag}_STEP_UP_PULLBACK_LOW",
            "step_ladder_pullback_low",
            up_pullback_alert["zoneLow"],
            f"{tf_tag} 向上中途折返预警区下沿",
        )
        _reg(
            f"{tf_tag}_STEP_UP_PULLBACK_HIGH",
            "step_ladder_pullback_high",
            up_pullback_alert["zoneHigh"],
            f"{tf_tag} 向上中途折返预警区上沿",
        )

    _reg(f"{tf_tag}_STEP_DOWN_PREMISE", "step_ladder_premise_high", dn_premise, f"{tf_tag} 向下阶梯防守前提顶线")
    for item in dn_steps:
        k = item["step"]
        _reg(f"{tf_tag}_STEP_DOWN_GATE_{k}", "step_ladder_gate", item["gatePrice"], f"{tf_tag} 向下第{k}关触发口")
        _reg(f"{tf_tag}_STEP_DOWN_Z{k}_LOW", "step_ladder_zone_low", item["zoneLow"], f"{tf_tag} 向下第{k}目标区下沿")
        _reg(
            f"{tf_tag}_STEP_DOWN_Z{k}_HIGH",
            "step_ladder_zone_high",
            item["zoneHigh"],
            f"{tf_tag} 向下第{k}目标区上沿",
        )
    if dn_bounce_alert:
        _reg(
            f"{tf_tag}_STEP_DOWN_BOUNCE_LOW",
            "step_ladder_bounce_low",
            dn_bounce_alert["zoneLow"],
            f"{tf_tag} 向下中途反弹预警区下沿",
        )
        _reg(
            f"{tf_tag}_STEP_DOWN_BOUNCE_HIGH",
            "step_ladder_bounce_high",
            dn_bounce_alert["zoneHigh"],
            f"{tf_tag} 向下中途反弹预警区上沿",
        )

    upward_ladder = {
        "premiseFloor": up_premise,
        "nWave": up_nwave,
        "steps": up_steps,
        "pullbackAlertZone": up_pullback_alert,
        "fullTargetZone": (
            {"zoneLow": up_steps[-1]["zoneLow"], "zoneHigh": up_steps[-1]["zoneHigh"]} if up_steps else None
        ),
    }
    downward_ladder = {
        "premiseCeiling": dn_premise,
        "nWave": dn_nwave,
        "steps": dn_steps,
        "bounceAlertZone": dn_bounce_alert,
        "fullTargetZone": (
            {"zoneLow": dn_steps[-1]["zoneLow"], "zoneHigh": dn_steps[-1]["zoneHigh"]} if dn_steps else None
        ),
    }

    return {
        "ok": True,
        "currentPrice": _round_p(ref_price, ref_price, price_precision),
        "timeframe": tf_tag,
        "tacticalVolumeProfile": tactical_vp,
        "swingVolumeProfile": swing_vp,
        "upwardLadder": upward_ladder,
        "downwardLadder": downward_ladder,
        "structures": structures,
    }
