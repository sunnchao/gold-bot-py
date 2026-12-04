"""market_bars / strategy_plans / strategy_memory_logs 共享规范化辅助。

Spec §3.2 / §5.1 / §5.2 的纯函数部分:时间戳三层去重的第 1 层(格式归一)、
剧本自适应有效期计算、公式特征词检测。由 InMemory 与 SQLite 双端复用。
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from typing import Any

# ---------------------------------------------------------------- 时间戳归一
_MILLIS_THRESHOLD = 10_000_000_000  # > 1e10 视为毫秒


def normalize_bar_time(value: Any) -> int:
    """层 1:任意时间表示 → UTC 整秒 Unix 时间戳。

    支持:Unix 秒(int/str)、Unix 毫秒(>1e10)、ISO8601 / "YYYY.MM.DD HH:MM" 字符串。
    """
    if value is None:
        raise ValueError("bar time is None")
    if isinstance(value, bool):
        raise ValueError("bar time must not be boolean")
    if isinstance(value, (int, float)):
        sec = int(value)
        return sec // 1000 if sec > _MILLIS_THRESHOLD else sec
    text = str(value).strip()
    if not text:
        raise ValueError("bar time is empty")
    # 纯数字字符串
    if text.isdigit():
        sec = int(text)
        return sec // 1000 if sec > _MILLIS_THRESHOLD else sec
    # 浮点数字字符串
    try:
        sec = int(float(text))
        return sec // 1000 if sec > _MILLIS_THRESHOLD else sec
    except ValueError:
        pass
    # 日期字符串:兼容 ISO8601(含 Z 偏移)与 "2026.12.03 20:00"
    cleaned = text.replace("T", " ").replace("Z", "+00:00")
    cleaned = cleaned.replace(".", "/") if re.match(r"^\d{4}\.\d{2}\.\d{2}", cleaned) else cleaned
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return int(dt.timestamp())


def normalize_market_bars(bars: list[dict]) -> dict[int, dict]:
    """层 1 + 层 2:时间戳归一并批内去重(后者覆盖前者)。

    返回 {bar_time: normalized_bar};bar 携带的额外字段并入 payload。
    """
    deduped: dict[int, dict] = {}
    for bar in bars:
        sec = normalize_bar_time(bar.get("time", bar.get("bar_time")))
        known_keys = {"time", "bar_time", "open", "high", "low", "close", "volume"}
        extras = {k: v for k, v in bar.items() if k not in known_keys and not k.startswith("_")}
        record: dict[str, Any] = {
            "bar_time": sec,
            "open": float(bar.get("open", 0) or 0),
            "high": float(bar.get("high", 0) or 0),
            "low": float(bar.get("low", 0) or 0),
            "close": float(bar.get("close", 0) or 0),
            "volume": int(bar.get("volume", 0) or 0),
        }
        if extras:
            record["payload_json"] = json.dumps(extras, ensure_ascii=False, default=str)
        deduped[sec] = record  # 层 2:后者覆盖前者
    return deduped


# ---------------------------------------------------------------- 剧本有效期
PLAN_TTL_MINUTES: dict[str, int] = {"H1": 90, "H4": 270, "D1": 1500}


def compute_plan_expires_at(timeframe: str, bar_time: int) -> int:
    """Spec §5.1 自适应有效期:H1→+90m / H4→+270m / D1→+1500m。"""
    minutes = PLAN_TTL_MINUTES.get(timeframe.upper())
    if minutes is None:
        raise ValueError(f"unknown strategic timeframe {timeframe!r}")
    return int(bar_time) + minutes * 60


# ---------------------------------------------------------------- 公式特征词
FORMULA_KEYWORDS = ("ATR", "atr", "points", "点数", "约 ")


def contains_formula_keyword(text: str) -> bool:
    """Spec §6.2 §3:sl_basis / tp_basis 中不得出现公式特征词。"""
    return any(keyword in text for keyword in FORMULA_KEYWORDS)


# ---------------------------------------------------------------- 刷新屏障
def refreshing_key(account_id: str, symbol: str) -> str:
    return f"{account_id.strip().upper()}\x00{symbol.strip().upper()}"
