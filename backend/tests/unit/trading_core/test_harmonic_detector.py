"""镜像 packages/trading-core/src/harmonic/detector.spec.ts 并覆盖 11 类经典与拓展谐波形态（已完成 + 待形成）。"""

from __future__ import annotations

from typing import Any

from backend.trading_core.harmonic import (
    build_context,
    detect_forming_patterns,
    detect_patterns,
)

VALID_TYPES = {
    "gartley",
    "bat",
    "alt_bat",
    "butterfly",
    "crab",
    "deep_crab",
    "shark",
    "cypher",
    "five_zero",
    "three_drives",
    "abcd",
}


def make_bar(high: float, low: float, close: float, open_: float) -> dict[str, float]:
    return {"high": high, "low": low, "close": close, "open": open_}


def build_pivot_bars(pivots: list[tuple[int, float]], *, spread: float = 1.2) -> list[dict[str, float]]:
    """由拐点列表插值生成平滑 OHLC 序列，确保指定拐点成为精确局部极值。"""
    bars: list[dict[str, float]] = []
    for seg in range(len(pivots) - 1):
        i0, p0 = pivots[seg]
        i1, p1 = pivots[seg + 1]
        steps = max(1, i1 - i0)
        start = 0 if seg == 0 else 1
        for s in range(start, steps + 1):
            price = p0 + (p1 - p0) * (s / steps)
            hi = price + spread
            lo = price - spread
            if seg == 0 and s == 0:
                if p1 >= p0:
                    lo = p0
                else:
                    hi = p0
            if s == steps:
                if p1 >= p0:
                    hi = p1
                    lo = min(lo, p1 - spread * 0.4)
                else:
                    lo = p1
                    hi = max(hi, p1 + spread * 0.4)
            bars.append(
                {
                    "open": round(price, 2),
                    "high": round(hi, 2),
                    "low": round(lo, 2),
                    "close": round(price, 2),
                }
            )
    return bars


class TestDetectPatterns:
    def test_returns_empty_for_insufficient_bars(self) -> None:
        assert detect_patterns([], "H4") == []
        assert detect_patterns([make_bar(100, 95, 98, 97)], "H4") == []

    def test_detects_patterns_in_a_zigzag_series(self) -> None:
        bars = [
            make_bar(100, 98, 99, 98.5),  # X - high
            make_bar(96, 94, 95, 95.5),  # A - low
            make_bar(98, 96, 97, 97.5),  # B - high(XA 的 ~0.618 回撤)
            make_bar(95, 93, 94, 94.5),  # C - low
            make_bar(97, 95, 96, 96.5),  # D - potential PRZ
        ]
        patterns = detect_patterns(bars, "H4")
        assert isinstance(patterns, list)

    def test_sets_correct_fields_on_detected_patterns(self) -> None:
        prices = [100, 80, 92, 75, 88, 70, 85, 72, 90, 68, 82, 74, 86, 71, 83]
        bars = [make_bar(p + 2, p - 2, p, p + 1) for p in prices]
        patterns = detect_patterns(bars, "H1")
        for p in patterns:
            assert p["type"] in VALID_TYPES
            assert p["direction"] in ("bullish", "bearish")
            assert p["timeframe"] == "H1"
            assert 0 <= p["score"] <= 100


class TestBuildContext:
    def test_builds_context_from_multi_timeframe_bars(self) -> None:
        prices = [100, 80, 92, 75, 88, 70, 85, 72, 90, 68, 82, 74, 86, 71, 83, 78, 89, 73, 84, 77]

        def make_swing_bars() -> list[dict[str, float]]:
            return [make_bar(p + 2, p - 2, p, p + 1) for p in prices]

        ctx = build_context(make_swing_bars(), make_swing_bars(), make_swing_bars())
        assert isinstance(ctx["h4Patterns"], list)
        assert isinstance(ctx["h1Patterns"], list)
        assert isinstance(ctx["m30Patterns"], list)
        assert isinstance(ctx["directionBias"], str)
        assert isinstance(ctx["score"], (int, float))
        assert isinstance(ctx["summary"], str)

    def test_returns_neutral_context_for_empty_bars(self) -> None:
        ctx = build_context([], [], [])
        assert ctx["directionBias"] == "neutral"
        assert ctx["activePattern"] is None


class TestExtendedHarmonicPatterns:
    """逐一验证新增的 5 类拓展形态（Alt Bat / Cypher / Shark / 5-0 / Three Drives）与独立待形成 AB=CD。"""

    @staticmethod
    def _assert_forming_and_completed(
        *,
        pattern_type: str,
        direction: str,
        forming_pivots: list[tuple[int, float]],
        completed_d: tuple[int, float],
        bounce_after_d: tuple[int, float],
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        # 1) 待形成阶段（处于 CD 段推进中，尚未触及 D 点）
        forming_bars = build_pivot_bars(forming_pivots)
        forming_list = detect_forming_patterns(forming_bars, "H1", max_patterns=10)
        f_match = next(
            (p for p in forming_list if p["type"] == pattern_type and p["direction"] == direction),
            None,
        )
        assert f_match is not None, f"未检出待形成 {direction} {pattern_type}: {forming_list}"
        assert f_match["cConfirmed"] is True
        if direction == "bullish":
            assert f_match["stopLoss"] < f_match["przLow"]
            assert f_match["target1"] > f_match["przHigh"]
            assert f_match["target2"] > f_match["target1"]
        else:
            assert f_match["stopLoss"] > f_match["przHigh"]
            assert f_match["target1"] < f_match["przLow"]
            assert f_match["target2"] < f_match["target1"]

        # 2) 已完成阶段（触及 D 点并初步反弹确认，未破止损）
        completed_pivots = [*forming_pivots[:-1], completed_d, bounce_after_d]
        completed_bars = build_pivot_bars(completed_pivots)
        completed_list = detect_patterns(completed_bars, "H1")
        c_match = next(
            (
                p
                for p in completed_list
                if p["type"] == pattern_type and p["direction"] == direction and not p["invalidated"]
            ),
            None,
        )
        assert c_match is not None, f"未检出已完成 {direction} {pattern_type}: {completed_list}"
        assert c_match["status"] == "completed"
        return f_match, c_match

    def test_alternate_bat_forming_and_completed(self) -> None:
        # Bullish Alt Bat: X=3700, A=3800(XA=100), B=3761.8(0.382), C=3790.0(BC/AB=0.738), D=3687(1.13 XA)
        forming_pivots = [(0, 3760.0), (6, 3700.0), (14, 3800.0), (20, 3761.8), (26, 3790.0), (31, 3730.0)]
        f_pat, c_pat = self._assert_forming_and_completed(
            pattern_type="alt_bat",
            direction="bullish",
            forming_pivots=forming_pivots,
            completed_d=(34, 3687.0),
            bounce_after_d=(38, 3725.0),
        )
        assert abs(f_pat["przLow"] - 3687.0) <= 1.0
        assert abs(c_pat["dPrice"] - 3687.0) <= 1.0

    def test_cypher_forming_and_completed(self) -> None:
        # Bullish Cypher: X=3600, A=3700(XA=100), B=3650(0.50), C=3730(XC/XA=1.30), D=3627.82(0.786 XC)
        forming_pivots = [(0, 3660.0), (6, 3600.0), (14, 3700.0), (20, 3650.0), (27, 3730.0), (32, 3675.0)]
        f_pat, c_pat = self._assert_forming_and_completed(
            pattern_type="cypher",
            direction="bullish",
            forming_pivots=forming_pivots,
            completed_d=(35, 3627.82),
            bounce_after_d=(39, 3670.0),
        )
        assert 3626.5 <= f_pat["przLow"] <= 3629.0
        assert f_pat["stopLoss"] < 3600.0  # Cypher SL 守在 X 外侧
        assert abs(c_pat["dPrice"] - 3627.82) <= 1.0

    def test_shark_forming_and_completed(self) -> None:
        # Bullish Shark: X=3600, A=3700(XA=100), B=3650(0.50), C=3715(BC/AB=1.30, XC=115), D(0.886 XC)=3613.11
        forming_pivots = [(0, 3660.0), (6, 3600.0), (14, 3700.0), (20, 3650.0), (27, 3715.0), (32, 3660.0)]
        f_pat, c_pat = self._assert_forming_and_completed(
            pattern_type="shark",
            direction="bullish",
            forming_pivots=forming_pivots,
            completed_d=(35, 3613.11),
            bounce_after_d=(39, 3660.0),
        )
        assert 3612.0 <= f_pat["przLow"] <= 3614.5
        assert abs(c_pat["dPrice"] - 3613.11) <= 1.0

    def test_five_zero_forming_and_completed(self) -> None:
        # Bullish 5-0: X=3650, A=3700(XA=50), B=3630(AB=70, 1.40 XA), C=3756(BC=126, 1.80 AB), D(0.50 BC)=3693.0
        forming_pivots = [(0, 3700.0), (6, 3650.0), (12, 3700.0), (18, 3630.0), (26, 3756.0), (31, 3720.0)]
        f_pat, c_pat = self._assert_forming_and_completed(
            pattern_type="five_zero",
            direction="bullish",
            forming_pivots=forming_pivots,
            completed_d=(34, 3691.0),
            bounce_after_d=(38, 3735.0),
        )
        assert f_pat["abcdConfluence"] == "1.0 AB=CD"
        assert 3685.0 <= f_pat["przLow"] <= 3687.0
        assert 3692.0 <= f_pat["przHigh"] <= 3694.0
        assert c_pat["status"] == "completed"

    def test_three_drives_forming_and_completed(self) -> None:
        # Bearish Three Drives: X=3700, A=3650(XA=50), B=3713.6(1.272 XA), C=3674.3(0.618 AB), D=3737.89(1.618 BC)
        forming_pivots = [(0, 3640.0), (6, 3700.0), (12, 3650.0), (19, 3713.6), (25, 3674.3), (30, 3718.0)]
        f_pat, c_pat = self._assert_forming_and_completed(
            pattern_type="three_drives",
            direction="bearish",
            forming_pivots=forming_pivots,
            completed_d=(34, 3737.89),
            bounce_after_d=(38, 3695.0),
        )
        assert f_pat["abcdConfluence"] == "1.0 AB=CD"
        assert 3736.5 <= f_pat["przHigh"] <= 3739.0
        assert abs(c_pat["dPrice"] - 3737.89) <= 1.0

    def test_standalone_forming_abcd_fallback(self) -> None:
        # AB/XA = 60/300 = 0.20 (不匹配任何 5 点 XABCD)，但 A-B-C 满足标准待形成看空 AB=CD
        pivots = [(0, 3660.0), (6, 3950.0), (16, 3650.0), (22, 3710.0), (28, 3673.0), (33, 3708.0)]
        bars = build_pivot_bars(pivots)
        forming = detect_forming_patterns(bars, "H1", max_patterns=8)
        abcd_matches = [p for p in forming if p["type"] == "abcd" and p["direction"] == "bearish"]
        assert len(abcd_matches) >= 1
        targets = {round(p["przLow"], 1) for p in abcd_matches}
        assert 3733.0 in targets  # 1.0 AB=CD = 3673 + 60 = 3733.0
