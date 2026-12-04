"""战略层指标摘要：EA 只发 OHLCV 时必须在服务端补算指标（Spec §4.1 上下文完整性）。

生产 81124211 的 EA /bars 只带 open/high/low/close/volume，`_extract_indicator_summary`
若仅做字段搬运，LLM 收到的 indicators 恒为空，复盘结论里出现"趋势指标缺失"。
"""

from __future__ import annotations

import random

from backend.services.strategy.htf_cache import _extract_indicator_summary


def _bars(n: int) -> list[dict[str, float]]:
    random.seed(7)
    price = 2000.0
    out: list[dict[str, float]] = []
    for _ in range(n):
        price += random.uniform(-3, 3)
        out.append({"open": price - 1, "high": price + 2, "low": price - 2, "close": price, "volume": 100})
    return out


def test_indicators_are_computed_when_ea_sends_only_ohlcv() -> None:
    summary = _extract_indicator_summary(_bars(120))

    for key in ("ema20", "ema50", "rsi", "atr", "adx", "macd", "macd_signal", "macd_hist"):
        assert key in summary, f"{key} 未补算: {sorted(summary)}"
        assert isinstance(summary[key], (int, float))

    assert 0 <= summary["rsi"] <= 100
    assert summary["atr"] > 0
    assert summary["bb_lower"] < summary["bb_middle"] < summary["bb_upper"]


def test_ea_reported_indicators_are_not_overwritten() -> None:
    bars = _bars(60)
    bars[-1]["ema20"] = 1234.5
    bars[-1]["rsi"] = 42.0

    summary = _extract_indicator_summary(bars)

    assert summary["ema20"] == 1234.5
    assert summary["rsi"] == 42.0


def test_short_history_returns_what_it_can() -> None:
    summary = _extract_indicator_summary(_bars(3))

    assert summary["close"]
    assert "ema50" not in summary
    assert "rsi" not in summary
