"""谐波形态检测器(镜像 packages/trading-core/src/harmonic/detector.ts)。

按 TS oracle 语义 1:1 移植:Gartley/Bat/Butterfly/Crab/Deep Crab/ABCD
形态检测、5 摆动窗口与 4 摆动回溯推断 C 点、PRZ/SL/TP 构建、评分,
以及多周期谐波上下文构建。
"""

from __future__ import annotations

import math
from fractions import Fraction
from typing import Any

# ---------------------------------------------------------------- 类型别名

HarmonicBar = dict[str, Any]
"""镜像 HarmonicBar:high/low/close/open。"""

HarmonicPattern = dict[str, Any]
"""镜像 HarmonicPattern:type/direction/timeframe/status + XABCD 点位、比率、PRZ、SL/TP、评分。"""

HarmonicContext = dict[str, Any]
"""镜像 HarmonicContext:h4/h1/m30 形态 + activePattern/directionBias/score/summary。"""

SwingPoint = dict[str, Any]
"""镜像 TS 内部类型 SwingPoint:{index, price, kind:'high'|'low'}。"""

RatioTarget = dict[str, Any]
"""镜像 TS 内部类型 RatioTarget:{value, tolerance}。"""

PatternSpec = dict[str, Any]
"""镜像 TS 内部类型 PatternSpec:{patternType, abTargets, xdTargets, cdTargets, abcdTargets}。"""

PatternCandidate = dict[str, Any]
"""镜像 TS 内部类型 PatternCandidate:候选形态的中间状态。"""

# ---------------------------------------------------------------- 常量

DIRECTION_BULLISH = "bullish"
DIRECTION_BEARISH = "bearish"
STATUS_COMPLETED = "completed"
STATUS_FORMING = "forming"
STATUS_INVALID = "invalidated"
STATUS_NEUTRAL = "neutral"

PATTERN_GARTLEY = "gartley"
PATTERN_BAT = "bat"
PATTERN_ALT_BAT = "alt_bat"
PATTERN_BUTTERFLY = "butterfly"
PATTERN_CRAB = "crab"
PATTERN_ABCD = "abcd"
PATTERN_DEEP_CRAB = "deep_crab"
PATTERN_SHARK = "shark"
PATTERN_CYPHER = "cypher"
PATTERN_FIVE_ZERO = "five_zero"
PATTERN_THREE_DRIVES = "three_drives"

_TOLERANCE_BY_RATIO: dict[float, float] = {
    0.382: 0.04,
    0.500: 0.05,
    0.618: 0.05,
    0.786: 0.04,
    0.886: 0.04,
    1.000: 0.06,
    1.128: 0.05,
    1.272: 0.08,
    1.618: 0.10,
    2.240: 0.12,
    2.618: 0.15,
    3.140: 0.15,
    3.618: 0.18,
}


def target(value: float) -> RatioTarget:
    """镜像 target:构造比率目标,容差查表(缺失默认 0.05)。"""
    return {"value": value, "tolerance": _TOLERANCE_BY_RATIO.get(value, 0.05)}


_PATTERN_SPECS: list[PatternSpec] = [
    {
        "patternType": PATTERN_GARTLEY,
        "abTargets": [target(0.618)],
        "xdTargets": [target(0.786)],
        "cdTargets": [target(1.272), target(1.618)],
        "abcdTargets": [target(1.0)],
    },
    {
        "patternType": PATTERN_BAT,
        "abTargets": [target(0.382), target(0.500)],
        "xdTargets": [target(0.886)],
        "cdTargets": [target(1.618), target(2.618)],
        "abcdTargets": [target(1.0)],
    },
    {
        "patternType": PATTERN_BUTTERFLY,
        "abTargets": [target(0.786)],
        "xdTargets": [target(1.272), target(1.618)],
        "cdTargets": [target(1.618), target(2.618)],
        "abcdTargets": [target(1.0)],
    },
    {
        "patternType": PATTERN_CRAB,
        "abTargets": [target(0.382), target(0.618)],
        "xdTargets": [target(1.618)],
        "cdTargets": [target(2.618), target(3.140), target(3.618)],
        "abcdTargets": [target(1.0)],
    },
    {
        "patternType": PATTERN_DEEP_CRAB,
        "abTargets": [target(0.886)],
        "xdTargets": [target(1.128)],
        "cdTargets": [target(2.240), target(2.618), target(3.618)],
        "abcdTargets": [target(1.0)],
    },
    {
        "patternType": PATTERN_ABCD,
        "abTargets": [],
        "xdTargets": [],
        "cdTargets": [],
        "abcdTargets": [target(1.0)],
    },
]


# ---------------------------------------------------------------- 主检测


def detect_patterns(bars: list[HarmonicBar], timeframe: str) -> list[HarmonicPattern]:
    """镜像 detectPatterns:检测谐波形态并排序(DIndex 降序 → score 降序)。"""
    patterns: list[HarmonicPattern] = []
    swings = extract_swings(bars)
    if len(swings) < 4:
        return patterns

    start = len(swings) - 12
    if start < 0:
        start = 0

    # 5 摆动窗口:X, A, B, C, D
    for i in range(start, len(swings) - 4):
        x = swings[i]
        a = swings[i + 1]
        b = swings[i + 2]
        c = swings[i + 3]
        d = swings[i + 4]
        direction, ok = xabcd_direction(x, a, b, c, d)
        if not ok:
            continue

        for spec in _PATTERN_SPECS:
            candidate, valid = validate_candidate(spec, x, a, b, c, d, direction)
            if not valid:
                continue
            patterns.append(build_pattern(candidate, timeframe))

    # 4 摆动窗口:X, A, B, D——由比率反推 C
    for i in range(start, len(swings) - 3):
        x = swings[i]
        a = swings[i + 1]
        b = swings[i + 2]
        d = swings[i + 3]

        xab_ok_standard = (x["price"] > a["price"] and b["price"] > a["price"] and b["price"] < x["price"]) or (
            x["price"] < a["price"] and b["price"] < a["price"] and b["price"] > x["price"]
        )
        xab_ok_extension = (x["price"] >= a["price"] and b["price"] >= a["price"] and b["price"] <= x["price"]) or (
            x["price"] <= a["price"] and b["price"] <= a["price"] and b["price"] >= x["price"]
        )
        if not xab_ok_standard and not xab_ok_extension:
            continue

        direction = ""
        if x["price"] > a["price"] and d["price"] < b["price"]:
            direction = DIRECTION_BULLISH
        elif x["price"] < a["price"] and d["price"] > b["price"]:
            direction = DIRECTION_BEARISH
        if not direction:
            continue

        for spec in _PATTERN_SPECS:
            # 策略 1:CD/BC 反推
            for t in spec["cdTargets"]:
                cd_target_ratio = t["value"]
                c_price = (d["price"] + cd_target_ratio * b["price"]) / (1 + cd_target_ratio)

                if direction == DIRECTION_BULLISH:
                    if c_price >= b["price"] or c_price <= d["price"]:
                        continue
                else:
                    if c_price <= b["price"] or c_price >= d["price"]:
                        continue

                c = {
                    "index": b["index"] + 1,
                    "price": c_price,
                    "kind": "high" if direction == DIRECTION_BEARISH else "low",
                }

                candidate, ok = validate_candidate(spec, x, a, b, c, d, direction)
                if not ok:
                    continue

                dup = any(
                    p["dIndex"] == d["index"] and p["type"] == spec["patternType"] and p["direction"] == direction
                    for p in patterns
                )
                if dup:
                    continue
                patterns.append(build_pattern(candidate, timeframe))

            # 策略 2:CD/AB 反推
            for t in spec["abcdTargets"]:
                cd_ab_ratio = t["value"]
                ab = abs(b["price"] - a["price"])
                if direction == DIRECTION_BULLISH:
                    c_price = d["price"] + cd_ab_ratio * ab
                    if c_price >= b["price"] or c_price <= d["price"]:
                        continue
                else:
                    c_price = d["price"] - cd_ab_ratio * ab
                    if c_price <= b["price"] or c_price >= d["price"]:
                        continue

                c = {
                    "index": b["index"] + 1,
                    "price": c_price,
                    "kind": "high" if direction == DIRECTION_BEARISH else "low",
                }

                candidate, ok = validate_candidate(spec, x, a, b, c, d, direction)
                if not ok:
                    continue

                dup = any(
                    p["dIndex"] == d["index"] and p["type"] == spec["patternType"] and p["direction"] == direction
                    for p in patterns
                )
                if dup:
                    continue
                patterns.append(build_pattern(candidate, timeframe))

    # 补充多尺度 ZigZag 已完成 5 点经典与拓展谐波形态
    existing_keys = {(p["type"], p["direction"], p["dIndex"]) for p in patterns}
    for ext_pat in detect_zigzag_completed_patterns(bars, timeframe):
        key = (ext_pat["type"], ext_pat["direction"], ext_pat["dIndex"])
        if key not in existing_keys:
            patterns.append(ext_pat)
            existing_keys.add(key)

    # 按 DIndex 降序,再按 score 降序
    patterns.sort(key=lambda p: (-p["dIndex"], -p["score"]))

    return patterns


# ---------------------------------------------------------------- 上下文构建


def build_context(h4: list[HarmonicBar], h1: list[HarmonicBar], m30: list[HarmonicBar]) -> HarmonicContext:
    """镜像 buildContext:构建多周期谐波上下文,选出最高分活跃形态。"""
    context: HarmonicContext = {
        "h4Patterns": detect_patterns(h4, "H4"),
        "h1Patterns": detect_patterns(h1, "H1"),
        "m30Patterns": detect_patterns(m30, "M30"),
        "activePattern": None,
        "directionBias": STATUS_NEUTRAL,
        "score": 0,
        "summary": "No completed harmonic pattern detected.",
    }

    all_patterns = context["h4Patterns"] + context["h1Patterns"] + context["m30Patterns"]

    for pattern in all_patterns:
        if pattern["invalidated"] or pattern["status"] == STATUS_INVALID:
            continue
        if context["activePattern"] is None or pattern["score"] > context["activePattern"]["score"]:
            context["activePattern"] = pattern

    if context["activePattern"] is not None:
        active = context["activePattern"]
        context["directionBias"] = active["direction"]
        context["score"] = active["score"]
        context["summary"] = (
            f"{active['timeframe']} {active['direction']} {active['type']} completed "
            f"score={active['score']} PRZ={_to_fixed(active['przLow'], 2)}-{_to_fixed(active['przHigh'], 2)}"
        )

    return context


# ---------------------------------------------------------------- 内部函数


def extract_swings(bars: list[HarmonicBar]) -> list[SwingPoint]:
    """镜像 extractSwings:基于 (high+low)/2 的价格序列提取摆动点。"""
    swings: list[SwingPoint] = []
    if len(bars) < 2:
        return swings

    prices: list[float] = [(b["high"] + b["low"]) / 2 for b in bars]

    direction = 0  # 1=up, -1=down
    for i in range(1, len(prices)):
        if prices[i] > prices[i - 1]:
            direction = 1
            break
        elif prices[i] < prices[i - 1]:
            direction = -1
            break
    if direction == 0:
        return swings

    extremum_idx = 0
    extremum_price = prices[0]

    for i in range(1, len(prices)):
        if direction == 1:
            if prices[i] > extremum_price:
                extremum_price = prices[i]
                extremum_idx = i
            if prices[i] < prices[i - 1]:
                swings.append({"index": extremum_idx, "price": bars[extremum_idx]["high"], "kind": "high"})
                direction = -1
                extremum_price = prices[i]
                extremum_idx = i
        else:
            if prices[i] < extremum_price:
                extremum_price = prices[i]
                extremum_idx = i
            if prices[i] > prices[i - 1]:
                swings.append({"index": extremum_idx, "price": bars[extremum_idx]["low"], "kind": "low"})
                direction = 1
                extremum_price = prices[i]
                extremum_idx = i

    # 最后的待定极值
    if direction == 1:
        swings.append({"index": extremum_idx, "price": bars[extremum_idx]["high"], "kind": "high"})
    else:
        swings.append({"index": extremum_idx, "price": bars[extremum_idx]["low"], "kind": "low"})

    # 只保留最近 20 个摆动点
    if len(swings) > 20:
        return swings[-20:]
    return swings


def xabcd_direction(x: SwingPoint, a: SwingPoint, b: SwingPoint, c: SwingPoint, d: SwingPoint) -> tuple[str, bool]:
    """镜像 xabcdDirection:判定 XABCD 五点的形态方向。"""
    # 标准谐波形态
    if (
        x["price"] > a["price"]
        and b["price"] > a["price"]
        and b["price"] < x["price"]
        and c["price"] < b["price"]
        and d["price"] < b["price"]
    ):
        return DIRECTION_BULLISH, True
    if (
        x["price"] < a["price"]
        and b["price"] < a["price"]
        and b["price"] > x["price"]
        and c["price"] > b["price"]
        and d["price"] > b["price"]
    ):
        return DIRECTION_BEARISH, True

    # ABCD / 扩展形态
    if (
        x["price"] >= a["price"]
        and b["price"] >= a["price"]
        and c["price"] < b["price"]
        and d["price"] < c["price"]
    ):
        return DIRECTION_BULLISH, True
    if (
        x["price"] <= a["price"]
        and b["price"] <= a["price"]
        and c["price"] > b["price"]
        and d["price"] > c["price"]
    ):
        return DIRECTION_BEARISH, True

    return "", False


def validate_candidate(
    spec: PatternSpec,
    x: SwingPoint,
    a: SwingPoint,
    b: SwingPoint,
    c: SwingPoint,
    d: SwingPoint,
    direction: str,
) -> tuple[PatternCandidate, bool]:
    """镜像 validateCandidate:校验比率目标、PRZ 投影与 D 点是否落入 PRZ。"""
    xa = abs(a["price"] - x["price"])
    ab = abs(b["price"] - a["price"])
    bc = abs(c["price"] - b["price"])
    cd = abs(d["price"] - c["price"])
    if xa == 0 or ab == 0 or bc == 0 or cd == 0:
        return {}, False

    candidate: PatternCandidate = {
        "spec": spec,
        "x": x,
        "a": a,
        "b": b,
        "c": c,
        "d": d,
        "direction": direction,
        "abRatio": ab / xa,
        "bcRatio": bc / ab,
        "cdRatio": cd / bc,
        "xdRatio": abs(d["price"] - x["price"]) / xa,
        "ratioQuality": 0,
        "przTargets": [],
        "expectedDLow": 0,
        "expectedDHigh": 0,
    }

    qualities: list[float] = []

    if len(spec["abTargets"]) > 0:
        quality, ok = best_ratio_quality(candidate["abRatio"], spec["abTargets"])
        if not ok:
            return candidate, False
        qualities.append(quality)
    if len(spec["xdTargets"]) > 0:
        quality, ok = best_ratio_quality(candidate["xdRatio"], spec["xdTargets"])
        if not ok:
            return candidate, False
        qualities.append(quality)
    if len(spec["cdTargets"]) > 0:
        quality, ok = best_ratio_quality(candidate["cdRatio"], spec["cdTargets"])
        if not ok:
            return candidate, False
        qualities.append(quality)
    if len(spec["abcdTargets"]) > 0:
        abcd_ratio = cd / ab
        quality, ok = best_ratio_quality(abcd_ratio, spec["abcdTargets"])
        if spec["patternType"] == PATTERN_ABCD and not ok:
            return candidate, False
        if ok:
            qualities.append(quality)

    if len(qualities) == 0:
        return candidate, False
    candidate["ratioQuality"] = average(qualities)
    candidate["przTargets"] = projected_d_targets(candidate)
    if len(candidate["przTargets"]) == 0:
        return candidate, False

    low, high = min_max(candidate["przTargets"])
    candidate["expectedDLow"] = low
    candidate["expectedDHigh"] = high
    if not price_in_range(candidate["d"]["price"], candidate["expectedDLow"], candidate["expectedDHigh"]):
        return candidate, False

    return candidate, True


def build_pattern(candidate: PatternCandidate, timeframe: str) -> HarmonicPattern:
    """镜像 buildPattern:由候选构建最终 HarmonicPattern。"""
    prz_low, prz_high = build_prz(candidate)
    invalidated = is_invalidated(candidate, prz_low, prz_high)
    status = STATUS_INVALID if invalidated else STATUS_COMPLETED
    score = score_candidate(candidate, timeframe, prz_low, prz_high, invalidated)

    stop_loss, target1, target2 = trade_levels(candidate, prz_low, prz_high)

    return {
        "type": candidate["spec"]["patternType"],
        "direction": candidate["direction"],
        "timeframe": timeframe,
        "status": status,
        "xIndex": candidate["x"]["index"],
        "aIndex": candidate["a"]["index"],
        "bIndex": candidate["b"]["index"],
        "cIndex": candidate["c"]["index"],
        "dIndex": candidate["d"]["index"],
        "xPrice": _round2(candidate["x"]["price"]),
        "aPrice": _round2(candidate["a"]["price"]),
        "bPrice": _round2(candidate["b"]["price"]),
        "cPrice": _round2(candidate["c"]["price"]),
        "dPrice": _round2(candidate["d"]["price"]),
        "abRatio": _round3(candidate["abRatio"]),
        "bcRatio": _round3(candidate["bcRatio"]),
        "cdRatio": _round3(candidate["cdRatio"]),
        "xdRatio": _round3(candidate["xdRatio"]),
        "przLow": _round2(prz_low),
        "przHigh": _round2(prz_high),
        "stopLoss": stop_loss,
        "target1": target1,
        "target2": target2,
        "invalidated": invalidated,
        "score": score,
        "confidence": _round3(score / 100),
        "reason": (
            f"AB/XA={_to_fixed(candidate['abRatio'], 3)}, BC/AB={_to_fixed(candidate['bcRatio'], 3)}, "
            f"CD/BC={_to_fixed(candidate['cdRatio'], 3)}, XD/XA={_to_fixed(candidate['xdRatio'], 3)}"
        ),
    }


def build_prz(candidate: PatternCandidate) -> tuple[float, float]:
    """镜像 buildPRZ:由 PRZ 目标与 D 点价格构建 PRZ 区间(带宽受限)。"""
    targets = list(candidate["przTargets"]) + [candidate["d"]["price"]]
    low, high = min_max(targets)

    price = abs(candidate["d"]["price"])
    max_width = max(abs(candidate["a"]["price"] - candidate["x"]["price"]) * 0.20, price * 0.0015)
    if max_width <= 0:
        return low, high

    mid = (low + high) / 2
    if high - low > max_width:
        low = mid - max_width / 2
        high = mid + max_width / 2
        if candidate["d"]["price"] < low:
            low = candidate["d"]["price"]
        if candidate["d"]["price"] > high:
            high = candidate["d"]["price"]
    return low, high


def trade_levels(candidate: PatternCandidate, prz_low: float, prz_high: float) -> tuple[float, float, float]:
    """镜像 tradeLevels:由 D 点与 XA 幅度计算 SL/T1/T2。"""
    range_size = abs(candidate["a"]["price"] - candidate["d"]["price"])
    if range_size == 0:
        range_size = abs(candidate["x"]["price"] - candidate["a"]["price"]) * 0.5

    if candidate["direction"] == DIRECTION_BULLISH:
        stop_loss = _round2(prz_low - abs(candidate["x"]["price"] - candidate["a"]["price"]) * 0.10)
        target1 = _round2(candidate["d"]["price"] + range_size * 0.382)
        target2 = _round2(candidate["d"]["price"] + range_size * 0.618)
        return stop_loss, target1, target2

    stop_loss = _round2(prz_high + abs(candidate["x"]["price"] - candidate["a"]["price"]) * 0.10)
    target1 = _round2(candidate["d"]["price"] - range_size * 0.382)
    target2 = _round2(candidate["d"]["price"] - range_size * 0.618)
    return stop_loss, target1, target2


def is_invalidated(candidate: PatternCandidate, prz_low: float, prz_high: float) -> bool:
    """镜像 isInvalidated:D 点超出 PRZ + buffer 则形态失效。"""
    buffer = abs(candidate["a"]["price"] - candidate["x"]["price"]) * 0.10
    if candidate["direction"] == DIRECTION_BULLISH:
        return candidate["d"]["price"] < prz_low - buffer
    return candidate["d"]["price"] > prz_high + buffer


def score_candidate(
    candidate: PatternCandidate, timeframe: str, prz_low: float, prz_high: float, invalidated: bool
) -> int:
    """镜像 scoreCandidate:比率质量 + PRZ 质量 + 完成 + 周期分,失效扣 30 并钳制到 [0,100]。"""
    ratio_score = candidate["ratioQuality"] * 40

    width = abs(prz_high - prz_low)
    xa = abs(candidate["a"]["price"] - candidate["x"]["price"])
    prz_score = 20.0
    if xa > 0:
        prz_score = clamp_float(20 - (width / xa) * 40, 0, 20)

    completion_score = 15
    timeframe_scores: dict[str, int] = {"H4": 8, "H1": 8, "M30": 10}
    timeframe_score = timeframe_scores.get(timeframe, 5)

    score = _math_round(ratio_score + prz_score + completion_score + timeframe_score)
    if invalidated:
        score -= 30
    return clamp_int(score, 0, 100)


def projected_d_targets(candidate: PatternCandidate) -> list[float]:
    """镜像 projectedDTargets:由 XD/CD/ABCD 各比率投影 D 点目标。"""
    targets: list[float] = []
    xa = abs(candidate["a"]["price"] - candidate["x"]["price"])
    bc = abs(candidate["c"]["price"] - candidate["b"]["price"])
    ab = abs(candidate["b"]["price"] - candidate["a"]["price"])

    for ratio in candidate["spec"]["xdTargets"]:
        if candidate["direction"] == DIRECTION_BULLISH:
            targets.append(candidate["x"]["price"] - xa * ratio["value"])
        else:
            targets.append(candidate["x"]["price"] + xa * ratio["value"])
    for ratio in candidate["spec"]["cdTargets"]:
        if candidate["direction"] == DIRECTION_BULLISH:
            targets.append(candidate["c"]["price"] - bc * ratio["value"])
        else:
            targets.append(candidate["c"]["price"] + bc * ratio["value"])
    for ratio in candidate["spec"]["abcdTargets"]:
        if candidate["direction"] == DIRECTION_BULLISH:
            targets.append(candidate["c"]["price"] - ab * ratio["value"])
        else:
            targets.append(candidate["c"]["price"] + ab * ratio["value"])
    return targets


def best_ratio_quality(value: float, targets: list[RatioTarget]) -> tuple[float, bool]:
    """镜像 bestRatioQuality:对目标比率取最佳质量分(容差内线性衰减)。"""
    best = 0.0
    for t in targets:
        delta = abs(value - t["value"])
        if delta > t["tolerance"]:
            continue
        quality = 1 - delta / t["tolerance"]
        if quality > best:
            best = quality
    return best, best > 0


def min_max(values: list[float]) -> tuple[float, float]:
    """镜像 minMax:返回 [最低, 最高]。"""
    low = values[0]
    high = values[0]
    for v in values[1:]:
        if v < low:
            low = v
        if v > high:
            high = v
    return low, high


def price_in_range(price: float, low: float, high: float) -> bool:
    """镜像 priceInRange:low/high 无序时先交换,再判断闭区间包含。"""
    if low > high:
        low, high = high, low
    return low <= price <= high


def average(values: list[float]) -> float:
    """镜像 average:算术平均。"""
    return sum(values) / len(values)


def clamp_float(value: float, low: float, high: float) -> float:
    """镜像 clampFloat:Math.max(low, Math.min(high, value))。"""
    return max(low, min(high, value))


def clamp_int(value: int, low: int, high: int) -> int:
    """镜像 clampInt:Math.max(low, Math.min(high, value))。"""
    return max(low, min(high, value))


# ---------------------------------------------------------------- 数值助手


def _math_round(value: float) -> int:
    """镜像 JS Math.round:等价于 floor(x + 0.5)(半值朝 +∞ 取整)。"""
    return math.floor(value + 0.5)


def _round2(value: float) -> float:
    """镜像 TS round:Math.round(value * 100) / 100。"""
    return _math_round(value * 100) / 100


def _round3(value: float) -> float:
    """镜像 TS roundRatio:Math.round(value * 1000) / 1000。"""
    return _math_round(value * 1000) / 1000


def _to_fixed(value: float, digits: int) -> str:
    """镜像 JS Number.prototype.toFixed:tie 时取更大的 n(朝 +∞)。

    基于二进制浮点值的精确有理展开(Fraction),与 JS 在精确 double 上取整的
    语义一致,而非 Python 的 round-half-even 字符串格式化。
    """
    if math.isnan(value):
        return "NaN"
    if math.isinf(value):
        return "Infinity" if value > 0 else "-Infinity"
    scaled = Fraction(value) * (10**digits)
    q, r = divmod(scaled.numerator, scaled.denominator)
    n = q + (1 if r * 2 >= scaled.denominator else 0)
    sign = "-" if n < 0 else ""
    digit_str = str(abs(n)).zfill(digits + 1)
    if digits == 0:
        return f"{sign}{digit_str}"
    return f"{sign}{digit_str[:-digits]}.{digit_str[-digits:]}"


# ---------------------------------------------------------------- 多尺度已完成 + 待形成拓展谐波检测

_EXTENDED_SPECS: list[dict[str, Any]] = [
    {
        "type": PATTERN_BAT,
        "projectionBase": "XA",
        "abMin": 0.342,
        "abMax": 0.550,
        "abIdeal": (0.382, 0.500),
        "bcMin": 0.382,
        "bcMax": 0.886,
        "cBeyondA": False,
        "targets": (0.886,),
        "cdRange": (1.468, 2.768),
    },
    {
        "type": PATTERN_ALT_BAT,
        "projectionBase": "XA",
        "abMin": 0.320,
        "abMax": 0.422,
        "abIdeal": (0.382,),
        "bcMin": 0.382,
        "bcMax": 0.886,
        "cBeyondA": False,
        "targets": (1.130,),
        "cdRange": (1.900, 4.300),
    },
    {
        "type": PATTERN_GARTLEY,
        "projectionBase": "XA",
        "abMin": 0.568,
        "abMax": 0.668,
        "abIdeal": (0.618,),
        "bcMin": 0.382,
        "bcMax": 0.886,
        "cBeyondA": False,
        "targets": (0.786,),
        "cdRange": (1.172, 1.768),
    },
    {
        "type": PATTERN_BUTTERFLY,
        "projectionBase": "XA",
        "abMin": 0.736,
        "abMax": 0.836,
        "abIdeal": (0.786,),
        "bcMin": 0.382,
        "bcMax": 0.886,
        "cBeyondA": False,
        "targets": (1.272, 1.618),
        "cdRange": (1.468, 2.768),
    },
    {
        "type": PATTERN_CRAB,
        "projectionBase": "XA",
        "abMin": 0.342,
        "abMax": 0.668,
        "abIdeal": (0.382, 0.618),
        "bcMin": 0.382,
        "bcMax": 0.886,
        "cBeyondA": False,
        "targets": (1.618,),
        "cdRange": (2.090, 3.818),
    },
    {
        "type": PATTERN_DEEP_CRAB,
        "projectionBase": "XA",
        "abMin": 0.836,
        "abMax": 0.936,
        "abIdeal": (0.886,),
        "bcMin": 0.382,
        "bcMax": 0.886,
        "cBeyondA": False,
        "targets": (1.618,),
        "cdRange": (2.000, 3.818),
    },
    {
        "type": PATTERN_SHARK,
        "projectionBase": "XC",
        "abMin": 0.342,
        "abMax": 0.700,
        "abIdeal": (0.500,),
        "bcMin": 1.080,
        "bcMax": 1.680,
        "cBeyondA": True,
        "targets": (0.886, 1.130),
        "cdRange": (1.468, 2.400),
    },
    {
        "type": PATTERN_CYPHER,
        "projectionBase": "XC",
        "abMin": 0.342,
        "abMax": 0.668,
        "abIdeal": (0.382, 0.618),
        "bcMin": 1.050,
        "bcMax": 2.300,
        "xcXaRange": (1.130, 1.464),
        "cBeyondA": True,
        "targets": (0.786,),
        "cdRange": (1.150, 2.240),
    },
    {
        "type": PATTERN_FIVE_ZERO,
        "projectionBase": "BC",
        "abMin": 1.080,
        "abMax": 1.680,
        "abIdeal": (1.272, 1.414),
        "bcMin": 1.550,
        "bcMax": 2.320,
        "cBeyondA": True,
        "targets": (0.500,),
        "cdRange": (0.430, 0.570),
    },
    {
        "type": PATTERN_THREE_DRIVES,
        "projectionBase": "BC_EXT",
        "abMin": 1.180,
        "abMax": 1.720,
        "abIdeal": (1.272, 1.618),
        "bcMin": 0.558,
        "bcMax": 0.846,
        "cBeyondA": False,
        "targets": (1.272, 1.618),
        "cdRange": (1.180, 1.720),
        "cdAbRange": (0.820, 1.220),
    },
]


def _round_price(value: float, ref_price: float) -> float:
    """按品种价格量级动态保留小数位（黄金/指数 2 位，白银 3 位，外汇 5 位）。"""
    ref = abs(ref_price)
    if ref >= 100:
        return round(value, 2)
    if ref >= 10:
        return round(value, 3)
    return round(value, 5)


def _extract_zigzag_pivots(bars: list[HarmonicBar], pct: float) -> list[dict[str, Any]]:
    """基于高低点百分比反转提取 ZigZag 摆动点，并在末尾附带当前未确认极值点（live=True）。"""
    if len(bars) < 4 or pct <= 0:
        return []
    pivots: list[dict[str, Any]] = []
    direction = 0  # 1=up, -1=down
    ext_idx = 0
    ext_high = float(bars[0]["high"])
    ext_low = float(bars[0]["low"])

    for i in range(1, len(bars)):
        h = float(bars[i]["high"])
        lo = float(bars[i]["low"])
        if direction == 0:
            if ext_low > 0 and (h - ext_low) / ext_low >= pct:
                pivots.append({"index": ext_idx, "price": ext_low, "kind": "low", "live": False})
                direction = 1
                ext_idx, ext_high = i, h
            elif ext_high > 0 and (ext_high - lo) / ext_high >= pct:
                pivots.append({"index": ext_idx, "price": ext_high, "kind": "high", "live": False})
                direction = -1
                ext_idx, ext_low = i, lo
            else:
                if h > ext_high:
                    ext_high, ext_idx = h, i
                if lo < ext_low:
                    ext_low, ext_idx = lo, i
        elif direction == 1:
            if h >= ext_high:
                ext_high, ext_idx = h, i
            elif ext_high > 0 and (ext_high - lo) / ext_high >= pct:
                pivots.append({"index": ext_idx, "price": ext_high, "kind": "high", "live": False})
                direction = -1
                ext_idx, ext_low = i, lo
        else:
            if lo <= ext_low:
                ext_low, ext_idx = lo, i
            elif ext_low > 0 and (h - ext_low) / ext_low >= pct:
                pivots.append({"index": ext_idx, "price": ext_low, "kind": "low", "live": False})
                direction = 1
                ext_idx, ext_high = i, h

    if direction == 1:
        pivots.append({"index": ext_idx, "price": ext_high, "kind": "high", "live": True})
    elif direction == -1:
        pivots.append({"index": ext_idx, "price": ext_low, "kind": "low", "live": True})
    return pivots


def _forming_window_direction(
    x: dict[str, Any], a: dict[str, Any], b: dict[str, Any], c: dict[str, Any]
) -> str | None:
    if (
        x["kind"] == "low"
        and a["kind"] == "high"
        and b["kind"] == "low"
        and c["kind"] == "high"
        and a["price"] > x["price"]
        and b["price"] < a["price"]
        and c["price"] > b["price"]
    ):
        return DIRECTION_BULLISH
    if (
        x["kind"] == "high"
        and a["kind"] == "low"
        and b["kind"] == "high"
        and c["kind"] == "low"
        and a["price"] < x["price"]
        and b["price"] > a["price"]
        and c["price"] < b["price"]
    ):
        return DIRECTION_BEARISH
    return None


def _after_c_extremes(
    bars: list[HarmonicBar], c_index: int, ref_price: float
) -> tuple[float, float]:
    tail = bars[c_index + 1 :]
    if not tail:
        return ref_price, ref_price
    highs = [float(b["high"]) for b in tail] + [ref_price]
    lows = [float(b["low"]) for b in tail] + [ref_price]
    return max(highs), min(lows)


def _validate_xabc_legs(
    spec: dict[str, Any],
    direction: str,
    x: dict[str, Any],
    a: dict[str, Any],
    b: dict[str, Any],
    c: dict[str, Any],
) -> tuple[float, float, float, float, float, float] | None:
    """校验 X-A-B-C 前三段几何方向与比率，通过时返回 (xa, ab, bc, xc, ab_ratio, bc_ratio)。"""
    xa = abs(a["price"] - x["price"])
    ab = abs(b["price"] - a["price"])
    bc = abs(c["price"] - b["price"])
    xc = abs(c["price"] - x["price"])
    if xa <= 0 or ab <= 0 or bc <= 0 or xc <= 0:
        return None
    ab_ratio = ab / xa
    bc_ratio = bc / ab
    if not (spec["abMin"] <= ab_ratio <= spec["abMax"]):
        return None
    if not (spec["bcMin"] <= bc_ratio <= spec["bcMax"]):
        return None

    is_bull = direction == DIRECTION_BULLISH
    c_beyond_a = bool(spec["cBeyondA"])
    if c_beyond_a:
        if is_bull and c["price"] <= a["price"]:
            return None
        if (not is_bull) and c["price"] >= a["price"]:
            return None
    else:
        if is_bull and c["price"] > a["price"] * 1.001:
            return None
        if (not is_bull) and c["price"] < a["price"] * 0.999:
            return None

    xc_xa_range = spec.get("xcXaRange")
    if xc_xa_range is not None:
        xc_xa = xc / xa
        if not (xc_xa_range[0] <= xc_xa <= xc_xa_range[1]):
            return None

    return xa, ab, bc, xc, ab_ratio, bc_ratio


def _compute_extended_levels(
    *,
    spec: dict[str, Any],
    is_bull: bool,
    target_val: float,
    x_price: float,
    a_price: float,
    c_price: float,
    xa: float,
    ab: float,
    bc: float,
    xc: float,
    prz_low: float,
    prz_high: float,
) -> tuple[float, float, float]:
    """按形态族（XA / XC / BC / BC_EXT）计算精确结构止损位与两段斐波那契目标位。"""
    base = spec["projectionBase"]
    prz_mid = (prz_low + prz_high) / 2.0
    if base == "XC":
        cd_span = abs(c_price - prz_mid)
        tp1_r = 0.500 if spec["type"] == PATTERN_SHARK else 0.382
        if is_bull:
            stop_anchor = min(x_price, prz_low) if target_val <= 1.0 else prz_low
            return stop_anchor - xc * 0.06, prz_mid + cd_span * tp1_r, prz_mid + cd_span * 0.618
        stop_anchor = max(x_price, prz_high) if target_val <= 1.0 else prz_high
        return stop_anchor + xc * 0.06, prz_mid - cd_span * tp1_r, prz_mid - cd_span * 0.618

    if base == "BC":  # 5-0 pattern: SL 守在 0.618 BC 回撤外侧
        if is_bull:
            sl = min(c_price - bc * 0.630, prz_low - bc * 0.05)
            return sl, prz_mid + bc * 0.382, prz_mid + bc * 0.786
        sl = max(c_price + bc * 0.630, prz_high + bc * 0.05)
        return sl, prz_mid - bc * 0.382, prz_mid - bc * 0.786

    if base == "BC_EXT":  # Three Drives: SL 守在第三推极值外侧，目标看 A->D 总波段回撤
        ad_span = abs(a_price - prz_mid)
        if is_bull:
            return prz_low - ab * 0.10, prz_mid + ad_span * 0.382, prz_mid + ad_span * 0.618
        return prz_high + ab * 0.10, prz_mid - ad_span * 0.382, prz_mid - ad_span * 0.618

    # 标准 XA 族（Gartley / Bat / Alt Bat / Butterfly / Crab / Deep Crab）
    ad_span = abs(a_price - prz_mid)
    if is_bull:
        stop_anchor = min(x_price, prz_low) if target_val <= 1.0 else prz_low
        return stop_anchor - xa * 0.08, prz_mid + ad_span * 0.382, prz_mid + ad_span * 0.618
    stop_anchor = max(x_price, prz_high) if target_val <= 1.0 else prz_high
    return stop_anchor + xa * 0.08, prz_mid - ad_span * 0.382, prz_mid - ad_span * 0.618


def _project_spec_targets(
    *,
    spec: dict[str, Any],
    direction: str,
    x: dict[str, Any],
    a: dict[str, Any],
    b: dict[str, Any],
    c: dict[str, Any],
) -> list[dict[str, Any]]:
    """对通过 XABC 校验的结构投影每个目标 D 点、PRZ 共振带与风控/目标价位。"""
    legs = _validate_xabc_legs(spec, direction, x, a, b, c)
    if legs is None:
        return []
    xa, ab, bc, xc, ab_ratio, bc_ratio = legs
    is_bull = direction == DIRECTION_BULLISH
    base = spec["projectionBase"]
    abcd_100 = (c["price"] - ab) if is_bull else (c["price"] + ab)
    abcd_1272 = (c["price"] - 1.272 * ab) if is_bull else (c["price"] + 1.272 * ab)

    projections: list[dict[str, Any]] = []
    for target_val in spec["targets"]:
        if base == "XA":
            d_proj = (a["price"] - target_val * xa) if is_bull else (a["price"] + target_val * xa)
            ref_span = xa
        elif base == "XC":
            d_proj = (c["price"] - target_val * xc) if is_bull else (c["price"] + target_val * xc)
            ref_span = xc
        else:  # "BC" or "BC_EXT"
            d_proj = (c["price"] - target_val * bc) if is_bull else (c["price"] + target_val * bc)
            ref_span = bc
        if d_proj <= 0:
            continue
        if base == "BC_EXT":
            # Three Drives 第三推必须越过第二推 B 点极值
            if is_bull and d_proj >= b["price"]:
                continue
            if (not is_bull) and d_proj <= b["price"]:
                continue

        cd_len = (c["price"] - d_proj) if is_bull else (d_proj - c["price"])
        if cd_len <= 0:
            continue
        cd_bc = cd_len / bc
        if not (spec["cdRange"][0] <= cd_bc <= spec["cdRange"][1]):
            continue
        cd_ab_range = spec.get("cdAbRange")
        if cd_ab_range is not None and not (cd_ab_range[0] <= (cd_len / ab) <= cd_ab_range[1]):
            continue

        prz_points = [d_proj]
        abcd_confluence: str | None = None
        if base == "XA":
            for label, abcd_price in (("1.0 AB=CD", abcd_100), ("1.272 AB=CD", abcd_1272)):
                if abs(abcd_price - d_proj) <= xa * 0.08:
                    prz_points.append(abcd_price)
                    abcd_confluence = label
        elif base in ("BC", "BC_EXT") and abs(abcd_100 - d_proj) <= ref_span * 0.08:
            prz_points.append(abcd_100)
            abcd_confluence = "1.0 AB=CD"

        prz_low = min(prz_points)
        prz_high = max(prz_points)
        sl, tp1, tp2 = _compute_extended_levels(
            spec=spec,
            is_bull=is_bull,
            target_val=target_val,
            x_price=x["price"],
            a_price=a["price"],
            c_price=c["price"],
            xa=xa,
            ab=ab,
            bc=bc,
            xc=xc,
            prz_low=prz_low,
            prz_high=prz_high,
        )
        projections.append(
            {
                "targetVal": target_val,
                "dProj": d_proj,
                "refSpan": ref_span,
                "xa": xa,
                "ab": ab,
                "bc": bc,
                "xc": xc,
                "abRatio": ab_ratio,
                "bcRatio": bc_ratio,
                "cdBc": cd_bc,
                "przLow": prz_low,
                "przHigh": prz_high,
                "abcd100": abcd_100,
                "abcd1272": abcd_1272,
                "abcdConfluence": abcd_confluence,
                "sl": sl,
                "tp1": tp1,
                "tp2": tp2,
            }
        )
    return projections


def detect_zigzag_completed_patterns(
    bars: list[HarmonicBar],
    timeframe: str,
    *,
    zigzag_pcts: tuple[float, ...] = (0.005, 0.008, 0.012, 0.025),
) -> list[HarmonicPattern]:
    """基于多尺度 ZigZag 检测已完成的经典与拓展 5 点谐波形态（含 Shark/Cypher/5-0/Alt Bat/Three Drives）。"""
    if len(bars) < 6:
        return []
    ref_price = float(bars[-1]["close"])
    if ref_price <= 0:
        return []

    dedup: dict[tuple[str, str, int], HarmonicPattern] = {}
    for pct in zigzag_pcts:
        pivots = _extract_zigzag_pivots(bars, pct)
        if len(pivots) < 5:
            continue
        start_idx = max(0, len(pivots) - 8)
        for i in range(start_idx, len(pivots) - 4):
            x, a, b, c, d = pivots[i], pivots[i + 1], pivots[i + 2], pivots[i + 3], pivots[i + 4]
            direction = _forming_window_direction(x, a, b, c)
            if direction is None:
                continue
            is_bull = direction == DIRECTION_BULLISH
            if is_bull and (d["kind"] != "low" or d["price"] >= c["price"]):
                continue
            if (not is_bull) and (d["kind"] != "high" or d["price"] <= c["price"]):
                continue

            for spec in _EXTENDED_SPECS:
                for proj in _project_spec_targets(spec=spec, direction=direction, x=x, a=a, b=b, c=c):
                    tol = max(proj["refSpan"] * 0.05, abs(proj["dProj"]) * 0.002)
                    if not (proj["przLow"] - tol <= d["price"] <= proj["przHigh"] + tol):
                        continue

                    post_bars = bars[int(d["index"]) + 1 :]
                    if is_bull:
                        invalidated = d["price"] < proj["sl"] or any(
                            float(bar["low"]) < proj["sl"] for bar in post_bars
                        )
                    else:
                        invalidated = d["price"] > proj["sl"] or any(
                            float(bar["high"]) > proj["sl"] for bar in post_bars
                        )

                    d_err = abs(d["price"] - proj["dProj"]) / max(proj["refSpan"], 1e-9)
                    ab_err = min(abs(proj["abRatio"] - ideal) for ideal in spec["abIdeal"])
                    raw_score = 88.0 - d_err * 220.0 - ab_err * 80.0 + (6.0 if proj["abcdConfluence"] else 0.0)
                    if invalidated:
                        raw_score -= 30.0
                    score = clamp_int(_math_round(raw_score), 0, 100)

                    cd_actual = abs(d["price"] - c["price"]) / proj["bc"]
                    xd_actual = abs(d["price"] - x["price"]) / proj["xa"]
                    rp = lambda v: _round_price(v, ref_price)  # noqa: E731
                    prz_low = min(proj["przLow"], d["price"])
                    prz_high = max(proj["przHigh"], d["price"])
                    pat: HarmonicPattern = {
                        "type": spec["type"],
                        "direction": direction,
                        "timeframe": timeframe,
                        "status": STATUS_INVALID if invalidated else STATUS_COMPLETED,
                        "xIndex": int(x["index"]),
                        "aIndex": int(a["index"]),
                        "bIndex": int(b["index"]),
                        "cIndex": int(c["index"]),
                        "dIndex": int(d["index"]),
                        "xPrice": rp(x["price"]),
                        "aPrice": rp(a["price"]),
                        "bPrice": rp(b["price"]),
                        "cPrice": rp(c["price"]),
                        "dPrice": rp(d["price"]),
                        "abRatio": _round3(proj["abRatio"]),
                        "bcRatio": _round3(proj["bcRatio"]),
                        "cdRatio": _round3(cd_actual),
                        "xdRatio": _round3(xd_actual),
                        "przLow": rp(prz_low),
                        "przHigh": rp(prz_high),
                        "stopLoss": rp(proj["sl"]),
                        "target1": rp(proj["tp1"]),
                        "target2": rp(proj["tp2"]),
                        "invalidated": invalidated,
                        "score": score,
                        "confidence": _round3(score / 100.0),
                        "reason": (
                            f"AB/XA={_to_fixed(proj['abRatio'], 3)}, BC/AB={_to_fixed(proj['bcRatio'], 3)}, "
                            f"CD/BC={_to_fixed(cd_actual, 3)}, proj({spec['projectionBase']})={proj['targetVal']}"
                        ),
                    }
                    key = (pat["type"], pat["direction"], pat["dIndex"])
                    prev = dedup.get(key)
                    if prev is None or pat["score"] > prev["score"]:
                        dedup[key] = pat
    return list(dedup.values())


def _evaluate_forming_spec(
    *,
    spec: dict[str, Any],
    direction: str,
    x: dict[str, Any],
    a: dict[str, Any],
    b: dict[str, Any],
    c: dict[str, Any],
    ref_price: float,
    max_after_c: float,
    min_after_c: float,
    timeframe: str,
    zigzag_pct: float,
) -> list[dict[str, Any]]:
    is_bull = direction == DIRECTION_BULLISH
    c_beyond_a = bool(spec["cBeyondA"])
    # 校验 C 后行情尚未破坏 C/A 顶点边界
    if is_bull:
        c_limit = c["price"] * 1.001 if c_beyond_a else a["price"]
        if max_after_c > c_limit:
            return []
    else:
        c_limit = c["price"] * 0.999 if c_beyond_a else a["price"]
        if min_after_c < c_limit:
            return []

    results: list[dict[str, Any]] = []
    base = spec["projectionBase"]
    for proj in _project_spec_targets(spec=spec, direction=direction, x=x, a=a, b=b, c=c):
        prz_low = proj["przLow"]
        prz_high = proj["przHigh"]
        if is_bull and (min_after_c <= prz_high or ref_price <= prz_high):
            continue
        if (not is_bull) and (max_after_c >= prz_low or ref_price >= prz_low):
            continue

        dist = (ref_price - prz_high) if is_bull else (prz_low - ref_price)
        dist_pct = (dist / ref_price * 100.0) if ref_price > 0 else 0.0
        if dist_pct > 8.0:
            continue

        c_confirmed = not bool(c.get("live", False))
        stage = "awaiting_c_confirm" if not c_confirmed else ("approaching_prz" if dist_pct <= 0.8 else "cd_leg")
        ab_err = min(abs(proj["abRatio"] - ideal) for ideal in spec["abIdeal"])
        ratio_pts = max(0.0, 42.0 - ab_err * 120.0)
        confluence_pts = 16.0 if proj["abcdConfluence"] else 0.0
        confirm_pts = 15.0 if c_confirmed else 5.0
        prox_pts = max(0.0, 15.0 - dist_pct * 3.0)
        tf_pts = {"D1": 10.0, "H4": 10.0, "H1": 9.0, "M30": 7.0}.get(timeframe.upper(), 6.0)
        score = clamp_int(_math_round(ratio_pts + confluence_pts + confirm_pts + prox_pts + tf_pts), 0, 100)

        rp = lambda v: _round_price(v, ref_price)  # noqa: E731
        results.append(
            {
                "type": spec["type"],
                "direction": direction,
                "timeframe": timeframe.upper(),
                "status": STATUS_FORMING,
                "stage": stage,
                "cConfirmed": c_confirmed,
                "zigzagPct": round(zigzag_pct * 100.0, 2),
                "xIndex": int(x["index"]),
                "aIndex": int(a["index"]),
                "bIndex": int(b["index"]),
                "cIndex": int(c["index"]),
                "xPrice": rp(x["price"]),
                "aPrice": rp(a["price"]),
                "bPrice": rp(b["price"]),
                "cPrice": rp(c["price"]),
                "abRatio": _round3(proj["abRatio"]),
                "bcRatio": _round3(proj["bcRatio"]),
                "projectedXdRatio": proj["targetVal"],
                "projectedCdRatio": _round3(proj["cdBc"]),
                "projectionBase": base,
                "przLow": rp(prz_low),
                "przHigh": rp(prz_high),
                "abcd100Target": rp(proj["abcd100"]),
                "abcd1272Target": rp(proj["abcd1272"]),
                "abcdConfluence": proj["abcdConfluence"],
                "bTriggerPrice": rp(b["price"]),
                "cInvalidationPrice": rp(c["price"] if c_beyond_a else a["price"]),
                "stopLoss": rp(proj["sl"]),
                "target1": rp(proj["tp1"]),
                "target2": rp(proj["tp2"]),
                "distanceToPrz": rp(dist),
                "distancePct": round(dist_pct, 2),
                "score": score,
                "confidence": _round3(score / 100.0),
                "reason": (
                    f"Forming {direction} {spec['type']} ({stage}): "
                    f"AB/XA={_round3(proj['abRatio'])}, BC/AB={_round3(proj['bcRatio'])}, "
                    f"proj {base}={proj['targetVal']}, CD/BC={_round3(proj['cdBc'])}"
                    + (f" + {proj['abcdConfluence']}" if proj["abcdConfluence"] else "")
                ),
            }
        )
    return results


def _evaluate_forming_abcd(
    *,
    direction: str,
    x: dict[str, Any],
    a: dict[str, Any],
    b: dict[str, Any],
    c: dict[str, Any],
    ref_price: float,
    max_after_c: float,
    min_after_c: float,
    timeframe: str,
    zigzag_pct: float,
) -> list[dict[str, Any]]:
    """独立待形成 AB=CD（1.0 等距与 1.272 扩展）：当 A-B-C 满足 0.382-0.886 回撤时兜底识别。"""
    xa = abs(a["price"] - x["price"])
    ab = abs(b["price"] - a["price"])
    bc = abs(c["price"] - b["price"])
    if xa <= 0 or ab <= 0 or bc <= 0:
        return []
    bc_ratio = bc / ab
    if not (0.382 <= bc_ratio <= 0.886):
        return []
    is_bull = direction == DIRECTION_BULLISH
    if is_bull and (c["price"] > a["price"] or max_after_c > a["price"]):
        return []
    if (not is_bull) and (c["price"] < a["price"] or min_after_c < a["price"]):
        return []

    out: list[dict[str, Any]] = []
    c_confirmed = not bool(c.get("live", False))
    rp = lambda v: _round_price(v, ref_price)  # noqa: E731
    for abcd_mult in (1.0, 1.272):
        d_proj = (c["price"] - abcd_mult * ab) if is_bull else (c["price"] + abcd_mult * ab)
        if d_proj <= 0:
            continue
        if is_bull and (min_after_c <= d_proj or ref_price <= d_proj):
            continue
        if (not is_bull) and (max_after_c >= d_proj or ref_price >= d_proj):
            continue
        dist = (ref_price - d_proj) if is_bull else (d_proj - ref_price)
        dist_pct = (dist / ref_price * 100.0) if ref_price > 0 else 0.0
        if dist_pct > 6.0:
            continue
        cd_bc = (abcd_mult * ab) / bc
        ad_span = abs(a["price"] - d_proj)
        sl = (d_proj - ab * 0.15) if is_bull else (d_proj + ab * 0.15)
        tp1 = (d_proj + ad_span * 0.382) if is_bull else (d_proj - ad_span * 0.382)
        tp2 = (d_proj + ad_span * 0.618) if is_bull else (d_proj - ad_span * 0.618)
        stage = "awaiting_c_confirm" if not c_confirmed else ("approaching_prz" if dist_pct <= 0.8 else "cd_leg")
        base_pts = 56.0 if abcd_mult == 1.0 else 52.0
        raw_pts = base_pts + (14.0 if c_confirmed else 4.0) + max(0.0, 12.0 - dist_pct * 3.0)
        score = clamp_int(_math_round(raw_pts), 0, 100)
        out.append(
            {
                "type": PATTERN_ABCD,
                "direction": direction,
                "timeframe": timeframe.upper(),
                "status": STATUS_FORMING,
                "stage": stage,
                "cConfirmed": c_confirmed,
                "zigzagPct": round(zigzag_pct * 100.0, 2),
                "xIndex": int(x["index"]),
                "aIndex": int(a["index"]),
                "bIndex": int(b["index"]),
                "cIndex": int(c["index"]),
                "xPrice": rp(x["price"]),
                "aPrice": rp(a["price"]),
                "bPrice": rp(b["price"]),
                "cPrice": rp(c["price"]),
                "abRatio": _round3(ab / xa),
                "bcRatio": _round3(bc_ratio),
                "projectedXdRatio": abcd_mult,
                "projectedCdRatio": _round3(cd_bc),
                "projectionBase": "AB",
                "przLow": rp(d_proj),
                "przHigh": rp(d_proj),
                "abcd100Target": rp((c["price"] - ab) if is_bull else (c["price"] + ab)),
                "abcd1272Target": rp((c["price"] - 1.272 * ab) if is_bull else (c["price"] + 1.272 * ab)),
                "abcdConfluence": f"{abcd_mult} AB=CD",
                "bTriggerPrice": rp(b["price"]),
                "cInvalidationPrice": rp(a["price"]),
                "stopLoss": rp(sl),
                "target1": rp(tp1),
                "target2": rp(tp2),
                "distanceToPrz": rp(dist),
                "distancePct": round(dist_pct, 2),
                "score": score,
                "confidence": _round3(score / 100.0),
                "reason": (
                    f"Forming {direction} abcd ({stage}): BC/AB={_round3(bc_ratio)}, "
                    f"CD={abcd_mult} AB, CD/BC={_round3(cd_bc)}"
                ),
            }
        )
    return out


_DEFAULT_ZIGZAG_PCTS: tuple[float, ...] = (0.005, 0.008, 0.012, 0.025)
_LOW_VOL_FX_ZIGZAG_PCTS: tuple[float, ...] = (0.0018, 0.003, 0.005, 0.008, 0.012)


def _resolve_adaptive_zigzag_pcts(bars: list[HarmonicBar]) -> tuple[float, ...]:
    """根据近期 K 线相对振幅自动选择 ZigZag 阈值（兼容低百分比波动的欧美/镑美直盘与高波动黄金/股指）。"""
    sample = bars[-60:]
    rel_ranges: list[float] = []
    for b in sample:
        c = float(b.get("close", 0) or 0)
        h = float(b.get("high", 0) or 0)
        lo = float(b.get("low", 0) or 0)
        if c > 0 and h >= lo > 0:
            rel_ranges.append((h - lo) / c)
    if rel_ranges and (sum(rel_ranges) / len(rel_ranges)) < 0.0020:
        return _LOW_VOL_FX_ZIGZAG_PCTS
    return _DEFAULT_ZIGZAG_PCTS


def detect_forming_patterns(
    bars: list[HarmonicBar],
    timeframe: str,
    *,
    zigzag_pcts: tuple[float, ...] | None = None,
    current_price: float | None = None,
    max_patterns: int = 6,
) -> list[dict[str, Any]]:
    """扫描当前 K 线末端正在酝酿的待形成谐波形态（11 类经典与拓展形态）。

    同时检查：
    1) C 点已确认、正在走 CD 段的形态（cConfirmed=True）；
    2) C 点暂在最新摆动极值、等待受阻确认的条件候选（cConfirmed=False）。
    """
    if len(bars) < 10:
        return []
    ref_price = float(current_price) if (current_price and current_price > 0) else float(bars[-1]["close"])
    if ref_price <= 0:
        return []

    effective_pcts = zigzag_pcts if zigzag_pcts else _resolve_adaptive_zigzag_pcts(bars)
    dedup: dict[tuple[Any, ...], dict[str, Any]] = {}
    for pct in effective_pcts:
        pivots = _extract_zigzag_pivots(bars, pct)
        if len(pivots) < 4:
            continue
        windows: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]] = []
        if len(pivots) >= 5 and pivots[-1].get("live"):
            windows.append((pivots[-5], pivots[-4], pivots[-3], pivots[-2]))
        windows.append((pivots[-4], pivots[-3], pivots[-2], pivots[-1]))

        for x, a, b, c in windows:
            direction = _forming_window_direction(x, a, b, c)
            if direction is None:
                continue
            max_after_c, min_after_c = _after_c_extremes(bars, int(c["index"]), ref_price)
            window_has_xabcd = False
            for spec in _EXTENDED_SPECS:
                matches = _evaluate_forming_spec(
                    spec=spec,
                    direction=direction,
                    x=x,
                    a=a,
                    b=b,
                    c=c,
                    ref_price=ref_price,
                    max_after_c=max_after_c,
                    min_after_c=min_after_c,
                    timeframe=timeframe,
                    zigzag_pct=pct,
                )
                for item in matches:
                    window_has_xabcd = True
                    key: tuple[Any, ...] = (
                        item["type"],
                        item["direction"],
                        item["xPrice"],
                        item["aPrice"],
                        item["bPrice"],
                        item["cPrice"],
                        item["projectedXdRatio"],
                    )
                    existing = dedup.get(key)
                    if existing is None or item["score"] > existing["score"]:
                        dedup[key] = item

            if not window_has_xabcd:
                for item in _evaluate_forming_abcd(
                    direction=direction,
                    x=x,
                    a=a,
                    b=b,
                    c=c,
                    ref_price=ref_price,
                    max_after_c=max_after_c,
                    min_after_c=min_after_c,
                    timeframe=timeframe,
                    zigzag_pct=pct,
                ):
                    key = (
                        item["type"],
                        item["direction"],
                        item["aPrice"],
                        item["bPrice"],
                        item["cPrice"],
                        item["projectedXdRatio"],
                    )
                    existing = dedup.get(key)
                    if existing is None or item["score"] > existing["score"]:
                        dedup[key] = item

    ranked = sorted(
        dedup.values(),
        key=lambda p: (not p["cConfirmed"], -p["score"], p["distancePct"]),
    )
    return ranked[:max_patterns]
