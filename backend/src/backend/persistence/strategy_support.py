"""market_bars / strategy_plans / strategy_memory_logs 共享规范化辅助。

Spec §3.2 / §5.1 / §5.2 的纯函数部分:时间戳三层去重的第 1 层(格式归一)、
剧本自适应有效期计算、公式特征词检测。由 InMemory 与 SQLite 双端复用。
"""

from __future__ import annotations

import json
import re
import time
from datetime import UTC, datetime, timedelta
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
MAX_PLAN_TRADING_DAYS: int = 3
# bar_time 是 EA 上报的 K 线 *开盘* 时间，有效期必须从收线开始算
TIMEFRAME_SECONDS: dict[str, int] = {"H1": 3600, "H4": 14400, "D1": 86400}


def broker_clock_offset_seconds(server_time: str, *, now_ts: float | None = None) -> int:
    """券商服务器时间相对 UTC 的偏移（秒，四舍五入到整刻钟消除心跳延迟抖动）。

    EA 上报的 bar_time 是 *券商服务器时间* 的 epoch，而服务端内部一律用真实 UTC 比较。
    XM 服务器为 UTC+2，两者相差 7200 秒。解析失败返回 0（退化为旧行为）。
    """
    raw = (server_time or "").strip()
    if not raw:
        return 0
    parsed: float | None = None
    for fmt in ("%Y.%m.%d %H:%M:%S", "%Y.%m.%d %H:%M"):
        try:
            parsed = datetime.strptime(raw, fmt).replace(tzinfo=UTC).timestamp()
            break
        except ValueError:
            continue
    if parsed is None:
        return 0
    now = time.time() if now_ts is None else now_ts
    return int(round((parsed - now) / 900.0) * 900)


def compute_plan_expires_at(timeframe: str, bar_time: int) -> int:
    """Spec §5.1 自适应有效期:H1→+90m / H4→+270m / D1→+1500m（基准时刻 + TTL）。"""
    minutes = PLAN_TTL_MINUTES.get(timeframe.upper())
    if minutes is None:
        raise ValueError(f"unknown strategic timeframe {timeframe!r}")
    return int(bar_time) + minutes * 60


def compute_plan_max_expires_at(
    start_utc: int,
    *,
    trading_days: int = MAX_PLAN_TRADING_DAYS,
    utc_offset_seconds: int = 0,
) -> int:
    """战略剧本最长有效期硬上限：从起算时刻往后推 N 个开盘日（默认 3 个交易日，跳过周六/周日）。

    按券商本地时间（UTC + utc_offset_seconds）判断开盘日（周一至周五），
    若起算时刻落在周末，则从下周一 00:00（券商时间）开始计数。返回值仍为真实 UTC epoch。
    """
    days_left = max(1, int(trading_days))
    offset = int(utc_offset_seconds)
    local_dt = datetime.fromtimestamp(int(start_utc) + offset, tz=UTC)
    if local_dt.weekday() >= 5:
        days_to_monday = 7 - local_dt.weekday()
        local_dt = (local_dt + timedelta(days=days_to_monday)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
    while days_left > 0:
        local_dt += timedelta(days=1)
        if local_dt.weekday() < 5:
            days_left -= 1
    return int(local_dt.timestamp()) - offset


def bar_close_utc(timeframe: str, bar_time: int, utc_offset_seconds: int = 0) -> int:
    """把 EA 上报的 K 线开盘时间换算成该 K 线 *收线* 的真实 UTC 时刻。

    EA 的 bar_time 是券商服务器时间的开盘时刻；服务端内部一律用真实 UTC。
    XM 服务器为 UTC+2，若直接拿 bar_time 当 UTC 会让剧本多活 2 小时。
    """
    tf = timeframe.upper()
    span = TIMEFRAME_SECONDS.get(tf)
    if span is None:
        raise ValueError(f"unknown strategic timeframe {timeframe!r}")
    return int(bar_time) - int(utc_offset_seconds) + span


# ---------------------------------------------------------------- 公式特征词
FORMULA_KEYWORDS = ("ATR", "atr", "points", "点数", "约 ")


def contains_formula_keyword(text: str) -> bool:
    """Spec §6.2 §3:sl_basis / tp_basis 中不得出现公式特征词。"""
    return any(keyword in text for keyword in FORMULA_KEYWORDS)


# ---------------------------------------------------------------- 刷新屏障
def refreshing_key(account_id: str, symbol: str) -> str:
    return f"{account_id.strip().upper()}\x00{symbol.strip().upper()}"


# ---------------------------------------------------------------- 拆单与 Ticket 解析
_LEG_A_RE = re.compile(r"\bA(?:_ok)?=(\d+)")
_LEG_B_RE = re.compile(r"\bB(?:_ok)?=(\d+)")


def decode_ticket_list(raw: Any) -> list[int]:
    """解析 JSON 字符串或列表形式的 ticket 集合，保留正整数并去重保序。"""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            return []
    if not isinstance(raw, list):
        return []
    out: list[int] = []
    seen: set[int] = set()
    for item in raw:
        if isinstance(item, bool):
            continue
        try:
            val = int(item)
        except (TypeError, ValueError):
            continue
        if val > 0 and val not in seen:
            seen.add(val)
            out.append(val)
    return out


def parse_split_leg_tickets(
    ticket: int | None, error_text: str
) -> tuple[int | None, int | None, list[int]]:
    """解析 EA `/order_result` 拆单回报，返回 `(leg_a, leg_b, ordered_unique_tickets)`。

    支持格式：
    - `split;A=1001_0.06;B=1002_0.04`
    - `split_pending;A=2001_0.06;B=2002_0.04`
    - `split_pending;A=2001;B=2002`
    - `split;A_ok=1001;B_failed_err=...`
    - `split;A_failed;B_ok=1002`
    - 无拆单仅 `ticket=1001`
    """
    text = error_text or ""
    leg_a: int | None = None
    leg_b: int | None = None
    match_a = _LEG_A_RE.search(text)
    if match_a:
        val_a = int(match_a.group(1))
        if val_a > 0:
            leg_a = val_a
    match_b = _LEG_B_RE.search(text)
    if match_b:
        val_b = int(match_b.group(1))
        if val_b > 0:
            leg_b = val_b

    out: list[int] = []
    for cand in (leg_a, leg_b):
        if cand is not None and cand not in out:
            out.append(cand)
    if ticket is not None and not isinstance(ticket, bool):
        try:
            main_tid = int(ticket)
        except (TypeError, ValueError):
            main_tid = 0
        if main_tid > 0 and main_tid not in out:
            out.append(main_tid)
    return leg_a, leg_b, out
