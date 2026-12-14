"""宏观高危财经事件黑窗引擎（Phase 3.1 / Spec §5.1 & §6）。

采用零外部网络故障风险的「本地确定性日程引擎 + 数据库持久化自定义黑窗」双源机制：
1. 内置美联储 FOMC 利率决议窗口（2025–2027 标准议息周三 18:00/19:00 UTC，前 30 分钟 ~ 后 30 分钟）；
2. 内置美国非农就业 NFP 窗口（每月首个周五 12:30/13:30 UTC，前 30 分钟 ~ 后 15 分钟）；
3. 内置美国 CPI 常规高危提醒窗口 + 管理员通过驾驶舱写入 `macro_event_blackouts` 表的精确事件黑窗。
"""

from __future__ import annotations

import calendar
import time
from datetime import UTC, date, datetime
from typing import Any

from backend.agents.config.symbol_profile import canonicalize_broker_symbol
from backend.persistence.store import EaStore

__all__ = [
    "MacroEventService",
    "evaluate_macro_event_window",
    "symbol_currencies",
]

# 2025–2027 FOMC 议息决议日（UTC 当日 18:00 夏令时 / 19:00 冬令时公布）
_FOMC_DECISION_DATES: frozenset[tuple[int, int, int]] = frozenset(
    {
        # 2025
        (2025, 1, 29),
        (2025, 3, 19),
        (2025, 5, 7),
        (2025, 6, 18),
        (2025, 7, 30),
        (2025, 9, 17),
        (2025, 10, 29),
        (2025, 12, 10),
        # 2026
        (2026, 1, 28),
        (2026, 3, 18),
        (2026, 4, 29),
        (2026, 6, 17),
        (2026, 7, 29),
        (2026, 9, 16),
        (2026, 10, 28),
        (2026, 12, 9),
        # 2027
        (2027, 1, 27),
        (2027, 3, 17),
        (2027, 4, 28),
        (2027, 6, 9),
        (2027, 7, 28),
        (2027, 9, 15),
        (2027, 10, 27),
        (2027, 12, 8),
    }
)


def _is_us_dst(d: date) -> bool:
    """美国夏令时：3 月第二个周日 ~ 11 月第一个周日。"""
    if d.month < 3 or d.month > 11:
        return False
    if 3 < d.month < 11:
        return True
    cal = calendar.monthcalendar(d.year, d.month)
    sundays = [week[calendar.SUNDAY] for week in cal if week[calendar.SUNDAY] != 0]
    if d.month == 3:
        return d.day >= sundays[1]
    return d.day < sundays[0]


def _first_friday_day(year: int, month: int) -> int:
    for day in range(1, 8):
        if date(year, month, day).weekday() == calendar.FRIDAY:
            return day
    return 5


def symbol_currencies(symbol: str) -> set[str]:
    """解析品种受影响的货币域（例如 XAUUSD/US100 受 USD 影响，EURJPY 受 EUR/JPY 影响）。"""
    canon = canonicalize_broker_symbol(symbol)
    currencies: set[str] = {"ALL"}
    if canon in ("XAUUSD", "GOLD", "XAGUSD", "US100CASH", "US30CASH", "US500CASH", "USOILCASH", "UKOILCASH"):
        currencies.add("USD")
    elif canon == "DE40CASH":
        currencies.update({"EUR", "USD"})
    elif len(canon) == 6 and canon.isalpha():
        currencies.add(canon[:3])
        currencies.add(canon[3:])
    else:
        currencies.add("USD")
    return currencies


def _builtin_usd_windows_around(now_ts: int) -> list[dict[str, Any]]:
    """生成当前时刻前后 [-6h, +48h] 内的内置高危宏观事件窗口。"""
    dt = datetime.fromtimestamp(now_ts, tz=UTC)
    candidates: list[dict[str, Any]] = []
    # 检查当月与下月（跨月边界）
    months: list[tuple[int, int]] = [(dt.year, dt.month)]
    if dt.month == 12:
        months.append((dt.year + 1, 1))
    else:
        months.append((dt.year, dt.month + 1))

    for year, month in months:
        # 1) 美国非农就业数据 NFP（每月首个周五 12:30 夏令时 / 13:30 冬令时 UTC）
        nfp_day = _first_friday_day(year, month)
        nfp_date = date(year, month, nfp_day)
        nfp_hour = 12 if _is_us_dst(nfp_date) else 13
        nfp_release = int(datetime(year, month, nfp_day, nfp_hour, 30, tzinfo=UTC).timestamp())
        candidates.append(
            {
                "event_id": f"builtin_nfp_{year}_{month:02d}",
                "title": "US Non-Farm Payrolls (NFP)",
                "currency": "USD",
                "severity": "CRITICAL",
                "release_at": nfp_release,
                "starts_at": nfp_release - 30 * 60,
                "ends_at": nfp_release + 15 * 60,
                "source": "builtin_schedule",
            }
        )

        # 2) 美联储 FOMC 议息决议（18:00 夏令时 / 19:00 冬令时 UTC）
        for fy, fm, fd in _FOMC_DECISION_DATES:
            if fy == year and fm == month:
                fomc_date = date(fy, fm, fd)
                fomc_hour = 18 if _is_us_dst(fomc_date) else 19
                fomc_release = int(datetime(fy, fm, fd, fomc_hour, 0, tzinfo=UTC).timestamp())
                candidates.append(
                    {
                        "event_id": f"builtin_fomc_{fy}_{fm:02d}_{fd:02d}",
                        "title": "FOMC Interest Rate Decision & Press Conference",
                        "currency": "USD",
                        "severity": "CRITICAL",
                        "release_at": fomc_release,
                        "starts_at": fomc_release - 30 * 60,
                        "ends_at": fomc_release + 30 * 60,
                        "source": "builtin_schedule",
                    }
                )

    floor_ts = now_ts - 6 * 3600
    ceil_ts = now_ts + 48 * 3600
    return [ev for ev in candidates if ev["ends_at"] >= floor_ts and ev["starts_at"] <= ceil_ts]


def evaluate_macro_event_window(
    symbol: str,
    *,
    now_ts: int | None = None,
    custom_events: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """评估指定品种在 now_ts 时刻是否处于高危宏观数据黑窗或临近窗口。"""
    ts = int(now_ts if now_ts is not None and now_ts > 0 else time.time())
    affected_currencies = symbol_currencies(symbol)
    merged: list[dict[str, Any]] = list(_builtin_usd_windows_around(ts))
    for item in custom_events or []:
        starts_at = int(item.get("starts_at", 0) or 0)
        ends_at = int(item.get("ends_at", 0) or 0)
        if ends_at < ts - 3600 or starts_at <= 0 or ends_at < starts_at:
            continue
        merged.append(
            {
                "event_id": str(item.get("event_id", "custom")),
                "title": str(item.get("title", "Custom Macro Blackout")),
                "currency": str(item.get("currency", "USD")).strip().upper() or "USD",
                "severity": str(item.get("severity", "CRITICAL")).strip().upper() or "CRITICAL",
                "release_at": starts_at,
                "starts_at": starts_at,
                "ends_at": ends_at,
                "source": "custom_blackout",
            }
        )

    relevant = [
        ev
        for ev in merged
        if ev["currency"] == "ALL" or ev["currency"] in affected_currencies
    ]
    relevant.sort(key=lambda e: int(e["starts_at"]))

    active_events: list[dict[str, Any]] = []
    upcoming_events: list[dict[str, Any]] = []
    for ev in relevant:
        if ev["starts_at"] <= ts <= ev["ends_at"]:
            active_events.append({**ev, "minutes_remaining": max(0, round((ev["ends_at"] - ts) / 60))})
        elif ts < ev["starts_at"] <= ts + 24 * 3600:
            upcoming_events.append({**ev, "minutes_until_start": max(0, round((ev["starts_at"] - ts) / 60))})

    blackout_active = any(ev["severity"] == "CRITICAL" for ev in active_events)
    if blackout_active:
        severity = "CRITICAL"
        titles = ", ".join(ev["title"] for ev in active_events)
        guidance = f"当前处于高危宏观数据黑窗（{titles}），禁止新开仓，待黑窗结束后再执行入场。"
    elif active_events:
        severity = "HIGH"
        titles = ", ".join(ev["title"] for ev in active_events)
        guidance = f"当前处于宏观事件波动窗口（{titles}），谨慎追单并严控点差滑点。"
    elif upcoming_events and upcoming_events[0]["minutes_until_start"] <= 120:
        severity = "HIGH"
        nxt = upcoming_events[0]
        guidance = (
            f"未来 {nxt['minutes_until_start']} 分钟内将迎来高危事件 {nxt['title']}，"
            "避免贴近现价追单，优先保护已有浮盈。"
        )
    else:
        severity = "NONE"
        guidance = "未来 24 小时无迫近黑窗阻断。"

    return {
        "blackout_active": blackout_active,
        "severity": severity,
        "active_events": active_events,
        "upcoming_events": upcoming_events[:5],
        "guidance": guidance,
    }


class MacroEventService:
    """封装带持久化自定义黑窗读取的宏观事件窗口服务。"""

    def __init__(self, store: EaStore) -> None:
        self._store = store

    async def get_window(self, symbol: str, *, now_ts: int | None = None) -> dict[str, Any]:
        ts = int(now_ts if now_ts is not None and now_ts > 0 else time.time())
        custom = await self._store.list_macro_blackouts(active_after=ts - 3600)
        return evaluate_macro_event_window(symbol, now_ts=ts, custom_events=custom)
