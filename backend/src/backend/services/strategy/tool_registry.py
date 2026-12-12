"""战略层 ReAct 策略工具插件注册表与内置策略工具。

设计要点：
1. 统一注册接口 `StrategyToolRegistry`：后续补充任意新策略（背离/量价/突破/自定义因子等），
   只需在 Python 侧注册 `StrategyToolSpec` + `SKILL.md`，即可被战略层 ReAct 自动发现并调用；
2. 确定性只读安全：禁止工具名包含 `order`（延续战略层不直接下单的安全铁律），并内置单次复盘调用上限；
3. 结构槽位自动注册：策略工具算出的关键结构位（待形成谐波 PRZ/失效位、SMC OB/FVG、缠论中枢/波浪极值）
   自动追加注册到 `RunContext.candidate_structures`，确保 AI 引用这些 ID 提交剧本时能通过 `validator.py` 验真。
"""

from __future__ import annotations

import inspect
import math
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any

from backend.agents.agents._support import analyze_chanlun, analyze_elliott_wave
from backend.agents.agents.evidence_support import compute_evidence_support
from backend.agents.config.symbol_profile import get_symbol_profile
from backend.agents.tools.pattern_detector import detect_channel, detect_triangle, detect_wedge
from backend.agents.tools.sr_calculator import (
    calculate_fibonacci_extensions,
    find_psychological_levels,
)
from backend.agents.utils.price_validator import (
    validate_price_matches_asset_class,
    validate_price_range,
)
from backend.services.strategy.skills_registry import StrategySkillRegistry
from backend.services.strategy.validator import validate_strategy_plan
from backend.trading_core.engine.engine import analyze as analyze_quant_engine
from backend.trading_core.harmonic.detector import detect_forming_patterns, detect_patterns
from backend.trading_core.indicators.candlestick import (
    detect_all_candlestick_patterns,
    is_bearish,
    is_bullish,
)
from backend.trading_core.indicators.index import (
    adx as calc_adx,
)
from backend.trading_core.indicators.index import (
    atr as calc_atr,
)
from backend.trading_core.indicators.index import (
    detect_macd_divergence,
    detect_rsi_divergence,
    pivot_points,
)
from backend.trading_core.indicators.index import (
    ema as calc_ema,
)
from backend.trading_core.indicators.index import (
    macd as calc_macd,
)
from backend.trading_core.indicators.index import (
    rsi as calc_rsi,
)
from backend.trading_core.indicators.index import (
    stoch as calc_stoch,
)
from backend.trading_core.positionmgr.manager import evaluate_position_manager_commands
from backend.trading_core.smc.detector import (
    build_smc_context,
    has_cho_ch_in_direction,
    recent_sweep_in_direction,
    unfilled_fvgs_near_price,
    valid_obs_near_price,
)
from backend.trading_core.step_ladder.detector import build_step_ladder

__all__ = [
    "StrategyToolRegistry",
    "StrategyToolSpec",
    "create_default_strategy_tool_registry",
]

_TOOL_NAME_RE = re.compile(r"^[\w-]{1,64}$")

ToolHandler = Callable[[Any, dict[str, Any]], Awaitable[dict[str, Any]] | dict[str, Any]]


@dataclass(frozen=True)
class StrategyToolSpec:
    """单个可插拔 ReAct 策略工具规格。"""

    name: str
    description: str
    parameters: dict[str, Any]
    handler: ToolHandler
    max_calls_per_run: int = 3


class StrategyToolRegistry:
    """战略层扩展 Function 工具注册表与执行派发器。"""

    def __init__(self) -> None:
        self._specs: dict[str, StrategyToolSpec] = {}

    def register(self, spec: StrategyToolSpec) -> None:
        if not _TOOL_NAME_RE.match(spec.name):
            raise ValueError(f"Invalid strategy tool name: {spec.name!r}")
        if "order" in spec.name.lower():
            raise ValueError(f"Strategic read-only tool name must not contain 'order': {spec.name!r}")
        if not isinstance(spec.parameters, dict) or spec.parameters.get("type") != "object":
            raise ValueError(f"Strategy tool parameters must be a JSON Schema object: {spec.name!r}")
        self._specs[spec.name] = spec

    def get(self, name: str) -> StrategyToolSpec | None:
        return self._specs.get(name)

    def list_specs(self, allowed_names: Sequence[str] | None = None) -> list[StrategyToolSpec]:
        if allowed_names is None:
            return list(self._specs.values())
        ordered: list[StrategyToolSpec] = []
        for name in allowed_names:
            spec = self._specs.get(name)
            if spec is not None:
                ordered.append(spec)
        return ordered

    def to_pi_descriptors(self, allowed_names: Sequence[str] | None = None) -> list[dict[str, Any]]:
        """序列化为 `pi-runtime /v1/agent/strategic` 可直接挂载的 `extra_tools` 清单。"""
        return [
            {
                "name": spec.name,
                "description": spec.description,
                "parameters": spec.parameters,
            }
            for spec in self.list_specs(allowed_names)
        ]

    async def execute(
        self,
        tool_name: str,
        ctx: Any,
        args: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        spec = self._specs.get(tool_name)
        if spec is None:
            return {"ok": False, "error": f"Unknown strategy tool: {tool_name}"}

        counts: dict[str, int] = getattr(ctx, "tool_call_counts", {})
        used = int(counts.get(tool_name, 0))
        if used >= spec.max_calls_per_run:
            return {
                "ok": False,
                "error": (
                    f"Tool '{tool_name}' reached per-run limit ({spec.max_calls_per_run}); "
                    "reuse previous observations and proceed."
                ),
            }
        counts[tool_name] = used + 1

        safe_args = args if isinstance(args, dict) else {}
        raw = spec.handler(ctx, safe_args)
        result = await raw if inspect.isawaitable(raw) else raw
        payload = dict(result) if isinstance(result, dict) else {"result": result}

        new_structures = payload.pop("_register_structures", None)
        registered_ids = _merge_candidate_structures(ctx, new_structures)
        if registered_ids:
            payload["registered_structure_ids"] = registered_ids

        trace: list[dict[str, Any]] | None = getattr(ctx, "tool_trace", None)
        if isinstance(trace, list):
            trace.append(
                {
                    "tool": tool_name,
                    "args": safe_args,
                    "ok": bool(payload.get("ok", True)),
                    "registered_count": len(registered_ids),
                }
            )
        return payload


def _merge_candidate_structures(
    ctx: Any,
    items: list[dict[str, Any]] | None,
) -> list[str]:
    """把策略工具新发现的关键结构位去重并追加注册到 `ctx.candidate_structures`。"""
    if not items or not isinstance(items, list):
        return []
    candidates: list[dict[str, Any]] = getattr(ctx, "candidate_structures", [])
    existing_ids = {str(c.get("id", "")).strip() for c in candidates if str(c.get("id", "")).strip()}
    added_ids: list[str] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        struct_id = str(item.get("id", "")).strip()
        price = _safe_float(item.get("price"))
        if not struct_id or price <= 0:
            continue
        if struct_id not in existing_ids:
            candidates.append(item)
            existing_ids.add(struct_id)
        added_ids.append(struct_id)
    return added_ids


def _safe_float(value: Any) -> float:
    try:
        if value is None or isinstance(value, bool):
            return 0.0
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _ctx_bars(ctx: Any, timeframe: str) -> list[dict[str, Any]]:
    tf = timeframe.strip().upper()
    bars_map = getattr(ctx, "bars_by_tf", None)
    if isinstance(bars_map, dict) and bars_map.get(tf):
        return list(bars_map[tf])
    sp = getattr(ctx, "specialist_payload", None)
    if isinstance(sp, dict):
        bars = (sp.get("bars") or {}).get(tf)
        if isinstance(bars, list):
            return list(bars)
    return []


def _ctx_current_price(ctx: Any) -> float:
    live = getattr(ctx, "live_state", None) or {}
    tick = live.get("tick") if isinstance(live, dict) else {}
    if isinstance(tick, dict):
        bid = _safe_float(tick.get("bid"))
        ask = _safe_float(tick.get("ask"))
        if bid > 0 and ask > 0:
            return (bid + ask) / 2.0
        if bid > 0 or ask > 0:
            return bid or ask
    for tf in ("M15", "M30", "H1", "H4", "D1"):
        bars = _ctx_bars(ctx, tf)
        if bars:
            close = _safe_float(bars[-1].get("close"))
            if close > 0:
                return close
    return 0.0


def _to_ohlc_bars(raw_bars: list[dict[str, Any]]) -> list[dict[str, float]]:
    out: list[dict[str, float]] = []
    for bar in raw_bars:
        o = _safe_float(bar.get("open"))
        h = _safe_float(bar.get("high"))
        lo = _safe_float(bar.get("low"))
        c = _safe_float(bar.get("close"))
        if h > 0 and lo > 0 and c > 0:
            out.append({"open": o or c, "high": h, "low": lo, "close": c})
    return out


# ---------------------------------------------------------------- 内置工具 1: load_skill


def _make_load_skill_handler(skill_registry: StrategySkillRegistry) -> ToolHandler:
    def _handle(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
        raw_names = args.get("names")
        if raw_names is None and isinstance(args.get("name"), str):
            raw_names = [args["name"]]
        if not isinstance(raw_names, list) or not raw_names:
            return {"ok": False, "error": "Parameter 'names' must be a non-empty list of skill names."}

        loaded: dict[str, dict[str, Any]] = {}
        missing: list[str] = []
        loaded_list: list[str] | None = getattr(ctx, "loaded_skills", None)

        for raw in raw_names[:4]:
            name = str(raw).strip()
            if not name:
                continue
            skill = skill_registry.get_skill(name)
            if skill is None or not skill.enabled:
                missing.append(name)
                continue
            loaded[skill.name] = {
                "name": skill.name,
                "description": skill.description,
                "tools": list(skill.tools),
                "instructions": skill.body,
            }
            if isinstance(loaded_list, list) and skill.name not in loaded_list:
                loaded_list.append(skill.name)

        return {
            "ok": bool(loaded),
            "skills": loaded,
            "missing": missing,
        }

    return _handle


# ---------------------------------------------------------------- 内置工具 2: scan_harmonic_patterns


def _normalize_zigzag_pcts(raw: Any) -> tuple[float, ...] | None:
    if not isinstance(raw, list) or not raw:
        return None
    vals: list[float] = []
    for item in raw[:6]:
        v = _safe_float(item)
        if v <= 0:
            continue
        # 兼容传百分数（如 0.8 表示 0.8%）和小数（0.008）
        pct = v / 100.0 if v >= 0.1 else v
        if 0.0005 <= pct <= 0.15:
            vals.append(pct)
    return tuple(vals) if vals else None


def _find_harmonic_watersheds(forming_list: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """识别正反两个待形成谐波共享的分水岭关键价位（如 B 点 == 反向 A 点）。"""
    watersheds: list[dict[str, Any]] = []
    bulls = [p for p in forming_list if p.get("direction") == "bullish"]
    bears = [p for p in forming_list if p.get("direction") == "bearish"]
    for bull in bulls:
        for bear in bears:
            if bull["aPrice"] == bear["bPrice"] and bull["bPrice"] == bear["cPrice"]:
                watersheds.append(
                    {
                        "watershedPrice": bull["aPrice"],
                        "aboveTriggers": (
                            f"{bear['direction']} {bear['type']} toward PRZ {bear['przLow']}-{bear['przHigh']}"
                        ),
                        "belowTriggers": (
                            f"{bull['direction']} {bull['type']} toward PRZ {bull['przLow']}-{bull['przHigh']}"
                        ),
                    }
                )
    return watersheds


def _scan_harmonic_handler(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    raw_tfs = args.get("timeframes")
    tfs = (
        [str(t).strip().upper() for t in raw_tfs if str(t).strip().upper() in ("D1", "H4", "H1", "M30")]
        if isinstance(raw_tfs, list) and raw_tfs
        else ["H4", "H1", "M30"]
    )
    if not tfs:
        tfs = ["H4", "H1", "M30"]
    include_completed = bool(args.get("include_completed", True))
    include_forming = bool(args.get("include_forming", True))
    zigzag_pcts = _normalize_zigzag_pcts(args.get("zigzag_pcts"))
    current_price = _ctx_current_price(ctx)

    by_tf: dict[str, dict[str, Any]] = {}
    structures: list[dict[str, Any]] = []

    for tf in tfs:
        bars = _to_ohlc_bars(_ctx_bars(ctx, tf))
        if len(bars) < 10:
            by_tf[tf] = {"completed": [], "forming": [], "watersheds": []}
            continue

        completed = detect_patterns(bars[-150:], tf)[:3] if include_completed else []
        forming = (
            detect_forming_patterns(
                bars[-300:],
                tf,
                zigzag_pcts=zigzag_pcts,
                current_price=current_price or None,
                max_patterns=5,
            )
            if include_forming
            else []
        )
        watersheds = _find_harmonic_watersheds(forming)

        # 为待形成与已完成形态注册可被 validator 验真的结构槽位 ID
        for idx, fp in enumerate(forming[:3], start=1):
            tag = str(fp["type"]).upper()
            prefix = f"{tf}_FORMING_{tag}_{idx}"
            fp["structureIds"] = {
                "przLow": f"{prefix}_PRZ_LOW",
                "przHigh": f"{prefix}_PRZ_HIGH",
                "stopLoss": f"{prefix}_SL",
                "target1": f"{prefix}_TP1",
                "target2": f"{prefix}_TP2",
                "bTrigger": f"{prefix}_B_TRIGGER",
                "cInvalidation": f"{prefix}_C_INV",
            }
            for field_key, id_key, kind, label in (
                ("przLow", "przLow", "harmonic_forming_prz_low", "PRZ下沿"),
                ("przHigh", "przHigh", "harmonic_forming_prz_high", "PRZ上沿"),
                ("stopLoss", "stopLoss", "harmonic_forming_sl", "PRZ失效止损位"),
                ("target1", "target1", "harmonic_forming_tp1", "目标1(0.382 AD)"),
                ("target2", "target2", "harmonic_forming_tp2", "目标2(0.618 AD)"),
                ("bTriggerPrice", "bTrigger", "harmonic_forming_b", "B点推进触发位"),
                ("cInvalidationPrice", "cInvalidation", "harmonic_forming_c_inv", "形态失效分水岭"),
            ):
                val = _safe_float(fp.get(field_key))
                if val > 0:
                    structures.append(
                        {
                            "id": fp["structureIds"][id_key],
                            "timeframe": tf,
                            "kind": kind,
                            "price": val,
                            "description": f"{tf} 待形成{fp['direction']} {fp['type']} {label} @ {val}",
                        }
                    )

        for idx, cp in enumerate(completed[:2], start=1):
            for field_key, suffix, kind, label in (
                ("stopLoss", "SL", "harmonic_invalidation", "已完成谐波失效位"),
                ("target1", "TP1", "harmonic_target", "已完成谐波目标1"),
                ("target2", "TP2", "harmonic_target", "已完成谐波目标2"),
            ):
                val = _safe_float(cp.get(field_key))
                if val > 0:
                    structures.append(
                        {
                            "id": f"{tf}_HARMONIC_{suffix}_{idx}",
                            "timeframe": tf,
                            "kind": kind,
                            "price": val,
                            "description": f"{tf} {cp['direction']} {cp['type']} {label} @ {val}",
                        }
                    )

        by_tf[tf] = {
            "completed": completed,
            "forming": forming,
            "watersheds": watersheds,
        }

    return {
        "ok": True,
        "symbol": getattr(ctx, "symbol", ""),
        "currentPrice": round(current_price, 5) if current_price else 0.0,
        "timeframes": by_tf,
        "_register_structures": structures,
    }


# ---------------------------------------------------------------- 内置工具 3: scan_smc_structure


def _scan_smc_handler(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    raw_tfs = args.get("timeframes")
    tfs = (
        [str(t).strip().upper() for t in raw_tfs if str(t).strip().upper() in ("H4", "H1", "M30", "M15")]
        if isinstance(raw_tfs, list) and raw_tfs
        else ["H4", "H1", "M30"]
    )
    if not tfs:
        tfs = ["H4", "H1", "M30"]
    near_pct_raw = _safe_float(args.get("near_price_pct")) or 3.0
    near_ratio = near_pct_raw / 100.0 if near_pct_raw >= 0.2 else near_pct_raw
    current_price = _ctx_current_price(ctx)
    threshold = current_price * near_ratio if current_price > 0 else 1e9

    bars_h4 = _to_ohlc_bars(_ctx_bars(ctx, "H4"))[-200:]
    bars_h1 = _to_ohlc_bars(_ctx_bars(ctx, "H1"))[-200:]
    bars_m30 = _to_ohlc_bars(_ctx_bars(ctx, "M30"))[-200:]
    bars_m15 = _to_ohlc_bars(_ctx_bars(ctx, "M15"))[-200:]
    smc = build_smc_context(bars_h4, bars_h1, bars_m30, bars_m15)

    tf_key_map = {
        "H4": ("h4", bars_h4),
        "H1": ("h1", bars_h1),
        "M30": ("m30", bars_m30),
        "M15": ("m15", bars_m15),
    }

    by_tf: dict[str, Any] = {}
    structures: list[dict[str, Any]] = []

    for tf in tfs:
        prefix, tf_bars = tf_key_map[tf]
        obs = smc.get(f"{prefix}OBs") or []
        fvgs = smc.get(f"{prefix}FVGs") or []
        breaks = smc.get(f"{prefix}Breaks") or []
        sweeps = smc.get(f"{prefix}Sweeps") or []
        trend = smc.get(f"{prefix}TrendDirection", "NEUTRAL")

        valid_obs = [ob for ob in obs if ob.get("valid") and not ob.get("mitigated")]
        near_obs = valid_obs_near_price(valid_obs, current_price, threshold) if current_price > 0 else valid_obs
        top_obs = (near_obs or valid_obs)[-4:]

        unfilled_fvgs = [f for f in fvgs if not f.get("filled")]
        near_fvgs = (
            unfilled_fvgs_near_price(unfilled_fvgs, current_price, threshold)
            if current_price > 0
            else unfilled_fvgs
        )
        top_fvgs = (near_fvgs or unfilled_fvgs)[-4:]
        recent_breaks = breaks[-4:]
        recent_sweeps = sweeps[-4:]
        last_idx = max(0, len(tf_bars) - 1)

        for idx, ob in enumerate(top_obs, start=1):
            side = str(ob.get("side", "BUY")).upper()
            low_id = f"{tf}_SMC_OB_{side}_LOW_{idx}"
            high_id = f"{tf}_SMC_OB_{side}_HIGH_{idx}"
            ob["structureIds"] = {"low": low_id, "high": high_id}
            structures.append(
                {
                    "id": low_id,
                    "timeframe": tf,
                    "kind": f"smc_ob_{side.lower()}_low",
                    "price": ob["low"],
                    "description": f"{tf} SMC {side} OB 下沿 @ {ob['low']}",
                }
            )
            structures.append(
                {
                    "id": high_id,
                    "timeframe": tf,
                    "kind": f"smc_ob_{side.lower()}_high",
                    "price": ob["high"],
                    "description": f"{tf} SMC {side} OB 上沿 @ {ob['high']}",
                }
            )

        for idx, fvg in enumerate(top_fvgs, start=1):
            side = str(fvg.get("side", "BULL")).upper()
            low_id = f"{tf}_SMC_FVG_{side}_LOW_{idx}"
            high_id = f"{tf}_SMC_FVG_{side}_HIGH_{idx}"
            fvg["structureIds"] = {"low": low_id, "high": high_id}
            structures.append(
                {
                    "id": low_id,
                    "timeframe": tf,
                    "kind": f"smc_fvg_{side.lower()}_low",
                    "price": fvg["lowerBound"],
                    "description": f"{tf} SMC {side} FVG 下沿 @ {fvg['lowerBound']}",
                }
            )
            structures.append(
                {
                    "id": high_id,
                    "timeframe": tf,
                    "kind": f"smc_fvg_{side.lower()}_high",
                    "price": fvg["upperBound"],
                    "description": f"{tf} SMC {side} FVG 上沿 @ {fvg['upperBound']}",
                }
            )

        for idx, sw in enumerate(recent_sweeps[-2:], start=1):
            sw_id = f"{tf}_SMC_SWEEP_{idx}"
            sw["structureId"] = sw_id
            structures.append(
                {
                    "id": sw_id,
                    "timeframe": tf,
                    "kind": "smc_liquidity_sweep",
                    "price": sw["level"],
                    "description": f"{tf} SMC {sw.get('side', '')} 流动性扫荡位 @ {sw['level']}",
                }
            )

        by_tf[tf] = {
            "trendDirection": trend,
            "hasBullChoch": has_cho_ch_in_direction(breaks, "BULL"),
            "hasBearChoch": has_cho_ch_in_direction(breaks, "BEAR"),
            "recentBullSweep": recent_sweep_in_direction(sweeps, "BULL", last_idx, 12),
            "recentBearSweep": recent_sweep_in_direction(sweeps, "BEAR", last_idx, 12),
            "activeOrderBlocks": top_obs,
            "unfilledFvgs": top_fvgs,
            "recentBreaks": recent_breaks,
            "recentSweeps": recent_sweeps,
        }

    return {
        "ok": True,
        "symbol": getattr(ctx, "symbol", ""),
        "currentPrice": round(current_price, 5) if current_price else 0.0,
        "timeframes": by_tf,
        "_register_structures": structures,
    }


# ---------------------------------------------------------------- 内置工具 4: scan_chanlun_wave


def _describe_hub_position(price: float, hub: dict[str, Any] | None) -> str:
    if not hub or price <= 0:
        return "no_hub"
    zg = _safe_float(hub.get("zg"))
    zd = _safe_float(hub.get("zd"))
    gg = _safe_float(hub.get("gg"))
    dd = _safe_float(hub.get("dd"))
    if gg > 0 and price > gg:
        return "above_hub_gg_breakout"
    if zg > 0 and price > zg:
        return "above_hub_zg_potential_3rd_buy"
    if dd > 0 and price < dd:
        return "below_hub_dd_breakdown"
    if zd > 0 and price < zd:
        return "below_hub_zd_potential_3rd_sell"
    return "inside_hub_oscillation"


def _stroke_divergence_hint(strokes: list[dict[str, Any]]) -> str:
    if len(strokes) < 3:
        return "insufficient_strokes"
    last = strokes[-1]
    prev_same = next((s for s in reversed(strokes[:-1]) if s.get("direction") == last.get("direction")), None)
    if prev_same is None:
        return "no_comparable_stroke"
    last_len = abs(_safe_float(last.get("endPrice")) - _safe_float(last.get("startPrice")))
    prev_len = abs(_safe_float(prev_same.get("endPrice")) - _safe_float(prev_same.get("startPrice")))
    if prev_len <= 0:
        return "neutral"
    ratio = last_len / prev_len
    if ratio < 0.72:
        return f"possible_{last.get('direction')}_momentum_weakening (ratio={ratio:.2f})"
    if ratio > 1.25:
        return f"strong_{last.get('direction')}_extension (ratio={ratio:.2f})"
    return f"balanced_{last.get('direction')}_stroke (ratio={ratio:.2f})"


def _scan_chanlun_wave_handler(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    raw_tfs = args.get("timeframes")
    tfs = (
        [str(t).strip().upper() for t in raw_tfs if str(t).strip().upper() in ("D1", "H4", "H1", "M30")]
        if isinstance(raw_tfs, list) and raw_tfs
        else ["D1", "H4", "H1"]
    )
    if not tfs:
        tfs = ["D1", "H4", "H1"]
    current_price = _ctx_current_price(ctx)

    by_tf: dict[str, Any] = {}
    structures: list[dict[str, Any]] = []

    for tf in tfs:
        bars = _to_ohlc_bars(_ctx_bars(ctx, tf))[-200:]
        if len(bars) < 5:
            by_tf[tf] = {"chanlun": None, "elliottWave": None}
            continue

        chan_input = [{"index": i, **b} for i, b in enumerate(bars)]
        chan = analyze_chanlun(chan_input)
        hubs = chan.get("hubs") or []
        strokes = chan.get("strokes") or []
        fractals = chan.get("fractals") or []
        latest_hub = hubs[-1] if hubs else None

        for h_idx, hub in enumerate(hubs[-2:], start=1):
            for edge_name, key in (("ZG", "zg"), ("ZD", "zd"), ("GG", "gg"), ("DD", "dd")):
                val = _safe_float(hub.get(key))
                if val > 0:
                    structures.append(
                        {
                            "id": f"{tf}_HUB_{edge_name}_{h_idx}",
                            "timeframe": tf,
                            "kind": f"chanlun_hub_{key}",
                            "price": val,
                            "description": f"{tf} 缠论中枢{edge_name} @ {val}",
                        }
                    )
        for s_idx, stroke in enumerate(strokes[-2:], start=1):
            end_price = _safe_float(stroke.get("endPrice"))
            if end_price > 0:
                structures.append(
                    {
                        "id": f"{tf}_CHANLUN_STROKE_END_{s_idx}",
                        "timeframe": tf,
                        "kind": "chanlun_stroke_end",
                        "price": end_price,
                        "description": f"{tf} 缠论近期{stroke.get('direction', '')}笔终点 @ {end_price}",
                    }
                )

        closes = [b["close"] for b in bars if b["close"] > 0]
        wave = analyze_elliott_wave(closes) if len(closes) >= 2 else {}
        swings = wave.get("swingPoints") or []
        high_i = 0
        low_i = 0
        for pt in reversed(swings[-6:]):
            price = _safe_float(pt.get("price"))
            if price <= 0:
                continue
            kind = str(pt.get("type", "")).lower()
            if kind == "high":
                high_i += 1
                structures.append(
                    {
                        "id": f"{tf}_WAVE_HIGH_{high_i}",
                        "timeframe": tf,
                        "kind": "wave_swing_high",
                        "price": price,
                        "description": f"{tf} 波浪摆动高点 @ {price}",
                    }
                )
            elif kind == "low":
                low_i += 1
                structures.append(
                    {
                        "id": f"{tf}_WAVE_LOW_{low_i}",
                        "timeframe": tf,
                        "kind": "wave_swing_low",
                        "price": price,
                        "description": f"{tf} 波浪摆动低点 @ {price}",
                    }
                )

        by_tf[tf] = {
            "chanlun": {
                "hubCount": len(hubs),
                "latestHub": latest_hub,
                "priceVsLatestHub": _describe_hub_position(current_price, latest_hub),
                "recentStrokes": strokes[-4:],
                "strokeMomentumHint": _stroke_divergence_hint(strokes),
                "recentFractals": fractals[-4:],
            },
            "elliottWave": {
                "validation": wave.get("validation"),
                "confidence": wave.get("confidence", 0),
                "impulseWaves": wave.get("impulseWaves") or [],
                "correctiveWaves": wave.get("correctiveWaves") or [],
                "recentSwings": swings[-6:],
            },
        }

    return {
        "ok": True,
        "symbol": getattr(ctx, "symbol", ""),
        "currentPrice": round(current_price, 5) if current_price else 0.0,
        "timeframes": by_tf,
        "_register_structures": structures,
    }


# ---------------------------------------------------------------- 内置工具 5: scan_step_ladder


def _scan_step_ladder_handler(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    raw_swing_tf = str(args.get("swing_timeframe") or "H1").strip().upper()
    swing_tf = raw_swing_tf if raw_swing_tf in ("H1", "H4") else "H1"
    raw_tac_tf = str(args.get("tactical_timeframe") or "M15").strip().upper()
    tac_tf = raw_tac_tf if raw_tac_tf in ("M5", "M15", "M30") else "M15"

    swing_bars = _ctx_bars(ctx, swing_tf)
    if len(swing_bars) < 10 and swing_tf != "H1":
        swing_tf = "H1"
        swing_bars = _ctx_bars(ctx, "H1")

    tactical_bars = _ctx_bars(ctx, tac_tf)
    if len(tactical_bars) < 30:
        for fallback_tf in ("M5", "M15", "M30", "H1"):
            cand = _ctx_bars(ctx, fallback_tf)
            if len(cand) >= 30:
                tac_tf = fallback_tf
                tactical_bars = cand
                break

    htf_bars = _ctx_bars(ctx, "D1") or _ctx_bars(ctx, "H4") or swing_bars
    current_price = _ctx_current_price(ctx)
    sym_name = str(getattr(ctx, "symbol", "") or "")
    sym_precision = get_symbol_profile(sym_name).pricePrecision if sym_name else None

    ladder = build_step_ladder(
        swing_bars=swing_bars[-450:],
        tactical_bars=tactical_bars[-600:] if tactical_bars else None,
        htf_bars=htf_bars[-300:] if htf_bars else None,
        current_price=current_price or None,
        timeframe_label=swing_tf,
        price_precision=sym_precision,
    )
    if not ladder.get("ok"):
        return {
            "ok": False,
            "symbol": getattr(ctx, "symbol", ""),
            "error": ladder.get("error", "step_ladder_unavailable"),
        }

    structures = list(ladder.pop("structures", []))
    return {
        "ok": True,
        "symbol": getattr(ctx, "symbol", ""),
        "swingTimeframe": swing_tf,
        "tacticalTimeframe": tac_tf,
        **ladder,
        "_register_structures": structures,
    }


# ---------------------------------------------------------------- 内置工具 6: scan_price_action_patterns


def _classify_candle_signals(signals: list[str]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for sig in signals:
        bias = "bullish" if is_bullish(sig) else ("bearish" if is_bearish(sig) else "neutral")
        out.append({"pattern": sig, "bias": bias})
    return out


def _scan_price_action_handler(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    raw_tfs = args.get("timeframes")
    allowed = ("D1", "H4", "H1", "M30", "M15")
    tfs = (
        [str(t).strip().upper() for t in raw_tfs if str(t).strip().upper() in allowed]
        if isinstance(raw_tfs, list) and raw_tfs
        else ["H4", "H1", "M30"]
    )
    if not tfs:
        tfs = ["H4", "H1", "M30"]

    raw_lookback = int(_safe_float(args.get("lookback")) or 50)
    lookback = max(20, min(120, raw_lookback))
    current_price = _ctx_current_price(ctx)

    by_tf: dict[str, Any] = {}
    structures: list[dict[str, Any]] = []

    for tf in tfs:
        raw_bars = _ctx_bars(ctx, tf)
        ohlc = _to_ohlc_bars(raw_bars)
        if len(ohlc) < 10:
            by_tf[tf] = {
                "channels": [],
                "wedges": [],
                "triangles": [],
                "latestCandlesticks": [],
                "previousCandlesticks": [],
            }
            continue

        sliced_raw = raw_bars[-max(lookback + 10, 60) :]
        highs: list[float] = []
        lows: list[float] = []
        closes: list[float] = []
        volumes: list[float] = []
        for b in sliced_raw:
            h = _safe_float(b.get("high"))
            lo = _safe_float(b.get("low"))
            c = _safe_float(b.get("close"))
            if h > 0 and lo > 0 and c > 0:
                highs.append(h)
                lows.append(lo)
                closes.append(c)
                volumes.append(max(0.0, _safe_float(b.get("volume"))))

        eff_lookback = min(lookback, len(closes))
        channels = detect_channel(highs, lows, lookback=eff_lookback) if len(closes) >= 10 else []
        wedges = (
            detect_wedge(highs, lows, closes, volumes, lookback=eff_lookback)
            if len(closes) >= 10
            else []
        )
        triangles = (
            detect_triangle(highs, lows, closes, lookback=eff_lookback)
            if len(closes) >= 10
            else []
        )

        channels_out: list[dict[str, Any]] = []
        for idx, ch in enumerate(channels[:2], start=1):
            up_id = f"{tf}_CHANNEL_UPPER_{idx}"
            lo_id = f"{tf}_CHANNEL_LOWER_{idx}"
            up_val = round(float(ch.upperLine.end), 5)
            lo_val = round(float(ch.lowerLine.end), 5)
            if up_val > 0:
                structures.append(
                    {
                        "id": up_id,
                        "timeframe": tf,
                        "kind": "channel_upper",
                        "price": up_val,
                        "description": f"{tf} {ch.type} 通道上轨投影 @ {up_val}",
                    }
                )
            if lo_val > 0:
                structures.append(
                    {
                        "id": lo_id,
                        "timeframe": tf,
                        "kind": "channel_lower",
                        "price": lo_val,
                        "description": f"{tf} {ch.type} 通道下轨投影 @ {lo_val}",
                    }
                )
            channels_out.append(
                {
                    "type": ch.type,
                    "direction": ch.direction,
                    "upperEnd": up_val,
                    "lowerEnd": lo_val,
                    "upperSlope": round(float(ch.upperLine.slope), 6),
                    "lowerSlope": round(float(ch.lowerLine.slope), 6),
                    "confidence": ch.confidence,
                    "barsCount": ch.barsCount,
                    "structureIds": {"upper": up_id, "lower": lo_id},
                }
            )

        wedges_out: list[dict[str, Any]] = []
        for idx, wg in enumerate(wedges[:2], start=1):
            up_id = f"{tf}_WEDGE_UPPER_{idx}"
            lo_id = f"{tf}_WEDGE_LOWER_{idx}"
            bo_id = f"{tf}_WEDGE_BREAKOUT_{idx}"
            up_val = round(float(wg.upperLine.end), 5)
            lo_val = round(float(wg.lowerLine.end), 5)
            bo_val = round(float(wg.breakoutPrice), 5) if wg.breakoutPrice else 0.0
            struct_ids: dict[str, str] = {"upper": up_id, "lower": lo_id}
            if up_val > 0:
                structures.append(
                    {
                        "id": up_id,
                        "timeframe": tf,
                        "kind": "wedge_upper",
                        "price": up_val,
                        "description": f"{tf} {wg.type} 楔形上沿 @ {up_val}",
                    }
                )
            if lo_val > 0:
                structures.append(
                    {
                        "id": lo_id,
                        "timeframe": tf,
                        "kind": "wedge_lower",
                        "price": lo_val,
                        "description": f"{tf} {wg.type} 楔形下沿 @ {lo_val}",
                    }
                )
            if bo_val > 0:
                struct_ids["breakout"] = bo_id
                structures.append(
                    {
                        "id": bo_id,
                        "timeframe": tf,
                        "kind": "wedge_breakout",
                        "price": bo_val,
                        "description": f"{tf} {wg.type} 楔形突破确认位 @ {bo_val}",
                    }
                )
            wedges_out.append(
                {
                    "type": wg.type,
                    "direction": wg.direction,
                    "upperEnd": up_val,
                    "lowerEnd": lo_val,
                    "breakoutPrice": bo_val or None,
                    "confidence": wg.confidence,
                    "barsCount": wg.barsCount,
                    "structureIds": struct_ids,
                }
            )

        triangles_out: list[dict[str, Any]] = []
        for idx, tri in enumerate(triangles[:2], start=1):
            up_id = f"{tf}_TRIANGLE_UPPER_{idx}"
            lo_id = f"{tf}_TRIANGLE_LOWER_{idx}"
            apex_id = f"{tf}_TRIANGLE_APEX_{idx}"
            up_val = round(float(tri.upperLine.end), 5)
            lo_val = round(float(tri.lowerLine.end), 5)
            apex_val = round(float(tri.apexPrice), 5) if tri.apexPrice and tri.apexPrice > 0 else 0.0
            struct_ids = {"upper": up_id, "lower": lo_id}
            if up_val > 0:
                structures.append(
                    {
                        "id": up_id,
                        "timeframe": tf,
                        "kind": "triangle_upper",
                        "price": up_val,
                        "description": f"{tf} {tri.type} 三角形上沿 @ {up_val}",
                    }
                )
            if lo_val > 0:
                structures.append(
                    {
                        "id": lo_id,
                        "timeframe": tf,
                        "kind": "triangle_lower",
                        "price": lo_val,
                        "description": f"{tf} {tri.type} 三角形下沿 @ {lo_val}",
                    }
                )
            if apex_val > 0:
                struct_ids["apex"] = apex_id
                structures.append(
                    {
                        "id": apex_id,
                        "timeframe": tf,
                        "kind": "triangle_apex",
                        "price": apex_val,
                        "description": f"{tf} {tri.type} 三角形收敛顶点 @ {apex_val}",
                    }
                )
            triangles_out.append(
                {
                    "type": tri.type,
                    "direction": tri.direction,
                    "upperEnd": up_val,
                    "lowerEnd": lo_val,
                    "apexPrice": apex_val or None,
                    "confidence": tri.confidence,
                    "barsCount": tri.barsCount,
                    "structureIds": struct_ids,
                }
            )

        candle_window = ohlc[-10:]
        avg_range = (
            sum(b["high"] - b["low"] for b in candle_window) / len(candle_window)
            if candle_window
            else 0.0
        )
        candle_bars = [{**b, "atr": avg_range} for b in candle_window]
        latest_candles = (
            detect_all_candlestick_patterns(candle_bars, len(candle_bars) - 1)
            if len(candle_bars) >= 2
            else []
        )
        prev_candles = (
            detect_all_candlestick_patterns(candle_bars, len(candle_bars) - 2)
            if len(candle_bars) >= 3
            else []
        )

        by_tf[tf] = {
            "channels": channels_out,
            "wedges": wedges_out,
            "triangles": triangles_out,
            "latestCandlesticks": _classify_candle_signals(latest_candles),
            "previousCandlesticks": _classify_candle_signals(prev_candles),
        }

    return {
        "ok": True,
        "symbol": getattr(ctx, "symbol", ""),
        "currentPrice": round(current_price, 5) if current_price else 0.0,
        "timeframes": by_tf,
        "_register_structures": structures,
    }


# ---------------------------------------------------------------- 内置工具 7: scan_divergence_and_fibonacci


def _scan_divergence_fib_handler(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    raw_tfs = args.get("timeframes")
    allowed = ("D1", "H4", "H1", "M30")
    tfs = (
        [str(t).strip().upper() for t in raw_tfs if str(t).strip().upper() in allowed]
        if isinstance(raw_tfs, list) and raw_tfs
        else ["H4", "H1", "M30"]
    )
    if not tfs:
        tfs = ["H4", "H1", "M30"]

    raw_lookback = int(_safe_float(args.get("swing_lookback")) or 60)
    swing_lookback = max(20, min(150, raw_lookback))
    current_price = _ctx_current_price(ctx)
    sym_label = re.sub(r"[^A-Z0-9]", "", str(getattr(ctx, "symbol", "SYM")).upper()) or "SYM"

    by_tf: dict[str, Any] = {}
    structures: list[dict[str, Any]] = []

    for tf in tfs:
        raw_bars = _ctx_bars(ctx, tf)
        sliced = raw_bars[-max(swing_lookback + 45, 120) :]
        valid_bars: list[dict[str, Any]] = []
        for b in sliced:
            o = _safe_float(b.get("open"))
            h = _safe_float(b.get("high"))
            lo = _safe_float(b.get("low"))
            c = _safe_float(b.get("close"))
            if h > 0 and lo > 0 and c > 0:
                valid_bars.append(
                    {
                        "time": str(b.get("time", b.get("bar_time", ""))),
                        "open": o or c,
                        "high": h,
                        "low": lo,
                        "close": c,
                    }
                )
        if len(valid_bars) < 20:
            by_tf[tf] = {"divergences": [], "stochastic": None, "fibonacci": None, "pivots": None}
            continue

        highs = [b["high"] for b in valid_bars]
        lows = [b["low"] for b in valid_bars]
        closes = [b["close"] for b in valid_bars]
        rsi_vals = calc_rsi(closes, 14)
        macd_hist_vals = calc_macd(closes)["histogram"]
        stoch_vals = calc_stoch(highs, lows, closes, 14, 3)

        enriched: list[dict[str, Any]] = []
        for idx, b in enumerate(valid_bars):
            row = dict(b)
            if idx < len(rsi_vals) and math.isfinite(rsi_vals[idx]):
                row["rsi"] = rsi_vals[idx]
            if idx < len(macd_hist_vals) and math.isfinite(macd_hist_vals[idx]):
                row["macdHist"] = macd_hist_vals[idx]
            enriched.append(row)

        divergences: list[dict[str, Any]] = []
        rsi_div = detect_rsi_divergence(enriched)
        if rsi_div is not None:
            divergences.append(rsi_div)
        macd_div = detect_macd_divergence(enriched)
        if macd_div is not None:
            divergences.append(macd_div)

        stoch_info: dict[str, Any] | None = None
        k_list = stoch_vals["k"]
        d_list = stoch_vals["d"]
        if len(k_list) >= 2 and math.isfinite(k_list[-1]) and math.isfinite(d_list[-1]):
            k_now, d_now = k_list[-1], d_list[-1]
            k_prev, d_prev = k_list[-2], d_list[-2]
            zone = "overbought" if k_now >= 80 else ("oversold" if k_now <= 20 else "neutral")
            cross = "none"
            if math.isfinite(k_prev) and math.isfinite(d_prev):
                if k_prev <= d_prev and k_now > d_now:
                    cross = "bullish_cross"
                elif k_prev >= d_prev and k_now < d_now:
                    cross = "bearish_cross"
            stoch_info = {"k": round(k_now, 2), "d": round(d_now, 2), "zone": zone, "cross": cross}

        win = enriched[-min(swing_lookback, len(enriched)) :]
        high_idx = max(range(len(win)), key=lambda i: win[i]["high"])
        low_idx = min(range(len(win)), key=lambda i: win[i]["low"])
        swing_high = float(win[high_idx]["high"])
        swing_low = float(win[low_idx]["low"])
        diff = swing_high - swing_low

        fib_info: dict[str, Any] | None = None
        if diff > 0:
            impulse_dir = "bullish" if low_idx <= high_idx else "bearish"
            if impulse_dir == "bullish":
                ret_map = {
                    "236": round(swing_high - diff * 0.236, 5),
                    "382": round(swing_high - diff * 0.382, 5),
                    "500": round(swing_high - diff * 0.500, 5),
                    "618": round(swing_high - diff * 0.618, 5),
                    "786": round(swing_high - diff * 0.786, 5),
                }
                post_pullback = (
                    min(b["low"] for b in win[high_idx + 1 :])
                    if high_idx + 1 < len(win)
                    else swing_low
                )
                ext = calculate_fibonacci_extensions(swing_low, swing_high, post_pullback, "bullish")
            else:
                ret_map = {
                    "236": round(swing_low + diff * 0.236, 5),
                    "382": round(swing_low + diff * 0.382, 5),
                    "500": round(swing_low + diff * 0.500, 5),
                    "618": round(swing_low + diff * 0.618, 5),
                    "786": round(swing_low + diff * 0.786, 5),
                }
                post_pullback = (
                    max(b["high"] for b in win[low_idx + 1 :])
                    if low_idx + 1 < len(win)
                    else swing_high
                )
                ext = calculate_fibonacci_extensions(swing_high, swing_low, post_pullback, "bearish")

            ext_map = {
                "1272": round(float(ext.level_1_272), 5),
                "1618": round(float(ext.level_1_618), 5),
                "2000": round(float(ext.level_2_0), 5),
                "2618": round(float(ext.level_2_618), 5),
            }
            ret_ids: dict[str, str] = {}
            for ratio_key in ("382", "500", "618", "786"):
                val = ret_map[ratio_key]
                sid = f"{tf}_FIB_RET_{ratio_key}"
                ret_ids[ratio_key] = sid
                if val > 0:
                    structures.append(
                        {
                            "id": sid,
                            "timeframe": tf,
                            "kind": f"fib_retracement_{ratio_key}",
                            "price": val,
                            "description": f"{tf} {impulse_dir} 波段 0.{ratio_key} 斐波那契回撤 @ {val}",
                        }
                    )
            ext_ids: dict[str, str] = {}
            for ratio_key, label in (
                ("1272", "1.272"),
                ("1618", "1.618"),
                ("2000", "2.000"),
                ("2618", "2.618"),
            ):
                val = ext_map[ratio_key]
                sid = f"{tf}_FIB_EXT_{ratio_key}"
                ext_ids[ratio_key] = sid
                if val > 0:
                    structures.append(
                        {
                            "id": sid,
                            "timeframe": tf,
                            "kind": f"fib_extension_{ratio_key}",
                            "price": val,
                            "description": f"{tf} {impulse_dir} 波段 {label} 斐波那契扩展目标 @ {val}",
                        }
                    )
            fib_info = {
                "impulseDirection": impulse_dir,
                "swingHigh": round(swing_high, 5),
                "swingLow": round(swing_low, 5),
                "pullbackAnchor": round(post_pullback, 5),
                "retracements": ret_map,
                "extensions": ext_map,
                "structureIds": {"retracements": ret_ids, "extensions": ext_ids},
            }

        ref_bar = enriched[-2] if len(enriched) >= 2 else enriched[-1]
        piv = pivot_points(ref_bar["high"], ref_bar["low"], ref_bar["close"])
        piv_ids: dict[str, str] = {}
        piv_rounded: dict[str, float] = {}
        for p_key, suffix in (("pp", "P"), ("r1", "R1"), ("r2", "R2"), ("s1", "S1"), ("s2", "S2")):
            val = round(float(piv[p_key]), 5)
            piv_rounded[p_key] = val
            sid = f"{tf}_PIVOT_{suffix}"
            piv_ids[p_key] = sid
            if val > 0:
                structures.append(
                    {
                        "id": sid,
                        "timeframe": tf,
                        "kind": f"pivot_{p_key}",
                        "price": val,
                        "description": f"{tf} 经典枢轴位 {suffix} @ {val}",
                    }
                )

        by_tf[tf] = {
            "divergences": divergences,
            "stochastic": stoch_info,
            "fibonacci": fib_info,
            "pivots": {**piv_rounded, "structureIds": piv_ids},
        }

    psych_out: list[dict[str, Any]] = []
    if current_price > 0:
        psych_levels = find_psychological_levels(current_price, range_=max(current_price * 0.08, 1.0))
        psych_sorted = sorted(psych_levels, key=lambda item: abs(item.price - current_price))[:6]
        for idx, pl in enumerate(psych_sorted, start=1):
            sid = f"{sym_label}_PSYCH_{idx}"
            val = round(float(pl.price), 5)
            if val > 0:
                structures.append(
                    {
                        "id": sid,
                        "timeframe": "HTF",
                        "kind": "psychological_level",
                        "price": val,
                        "description": f"机构整数心理关口 ({pl.label}) @ {val}",
                    }
                )
                psych_out.append({"price": val, "label": pl.label, "structureId": sid})

    return {
        "ok": True,
        "symbol": getattr(ctx, "symbol", ""),
        "currentPrice": round(current_price, 5) if current_price else 0.0,
        "timeframes": by_tf,
        "psychologicalLevels": psych_out,
        "_register_structures": structures,
    }


# ---------------------------------------------------------------- 内置工具 8: scan_quant_strategy_signals


def _scan_quant_signals_handler(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    include_logs = bool(args.get("include_logs", True))
    current_price = _ctx_current_price(ctx)
    bars_input: dict[str, list[dict[str, Any]]] = {}
    for tf in ("H4", "H1", "M30", "M15"):
        tf_bars = _ctx_bars(ctx, tf)
        if tf_bars:
            bars_input[tf] = tf_bars[-250:]

    if not bars_input or current_price <= 0:
        return {
            "ok": False,
            "symbol": getattr(ctx, "symbol", ""),
            "error": "Insufficient multi-timeframe bars or current price for quant strategy engine.",
        }

    decision = analyze_quant_engine(
        {
            "accountId": getattr(ctx, "account_id", ""),
            "symbol": getattr(ctx, "symbol", ""),
            "price": current_price,
            "bars": bars_input,
        }
    )
    logs = decision.get("logs") or []
    return {
        "ok": True,
        "symbol": getattr(ctx, "symbol", ""),
        "currentPrice": round(current_price, 5),
        "decision": decision.get("decision", "no_signal"),
        "topSignal": decision.get("signal"),
        "diagnosticLogs": logs[-20:] if include_logs else [],
        "canProduceLiveCommands": False,
    }


# ---------------------------------------------------------------- 内置工具 9: diagnose_open_positions


def _enrich_h1_for_position_mgr(raw_bars: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], float, float]:
    sliced = raw_bars[-80:]
    valid: list[dict[str, Any]] = []
    for b in sliced:
        o = _safe_float(b.get("open"))
        h = _safe_float(b.get("high"))
        lo = _safe_float(b.get("low"))
        c = _safe_float(b.get("close"))
        if h > 0 and lo > 0 and c > 0:
            valid.append(
                {
                    "time": str(b.get("time", b.get("bar_time", ""))),
                    "open": o or c,
                    "high": h,
                    "low": lo,
                    "close": c,
                }
            )
    if len(valid) < 15:
        return valid, 0.0, 0.0

    highs = [b["high"] for b in valid]
    lows = [b["low"] for b in valid]
    closes = [b["close"] for b in valid]
    atr_s = calc_atr(highs, lows, closes, 14)
    rsi_s = calc_rsi(closes, 14)
    macd_h = calc_macd(closes)["histogram"]
    adx_s = calc_adx(highs, lows, closes, 14)
    ema20_s = calc_ema(closes, 20)
    ema50_s = calc_ema(closes, 50)

    atr_vals: list[float] = []
    for i, row in enumerate(valid):
        if i < len(atr_s) and math.isfinite(atr_s[i]) and atr_s[i] > 0:
            row["atr"] = atr_s[i]
            atr_vals.append(atr_s[i])
        if i < len(rsi_s) and math.isfinite(rsi_s[i]):
            row["rsi"] = rsi_s[i]
        if i < len(macd_h) and math.isfinite(macd_h[i]):
            row["macdHist"] = macd_h[i]
        if i < len(adx_s) and math.isfinite(adx_s[i]):
            row["adx"] = adx_s[i]
        if i < len(ema20_s) and math.isfinite(ema20_s[i]):
            row["ema20"] = ema20_s[i]
        if i < len(ema50_s) and math.isfinite(ema50_s[i]):
            row["ema50"] = ema50_s[i]

    latest_atr = atr_vals[-1] if atr_vals else 0.0
    avg_atr = (sum(atr_vals[:-1]) / len(atr_vals[:-1])) if len(atr_vals) > 1 else latest_atr
    return valid, latest_atr, avg_atr


def _diagnose_open_positions_handler(ctx: Any, _args: dict[str, Any]) -> dict[str, Any]:
    live = getattr(ctx, "live_state", None) or {}
    open_ai = [p for p in (live.get("open_positions") or []) if p.get("is_ai")]
    pending_ai = [p for p in (live.get("pending_orders") or []) if p.get("is_ai")]
    if not open_ai and not pending_ai:
        return {
            "ok": True,
            "symbol": getattr(ctx, "symbol", ""),
            "hasAiExposure": False,
            "openAiPositions": [],
            "pendingAiTickets": [],
            "technicalAdvisories": [],
        }

    current_price = _ctx_current_price(ctx)
    enriched_h1, latest_atr, avg_atr = _enrich_h1_for_position_mgr(_ctx_bars(ctx, "H1"))

    # 严格遵守“战略分析不考虑账户浮亏”：剥离金额浮盈亏字段，仅做纯价格结构与 ATR 距离技术诊断
    sanitized_inputs: list[dict[str, Any]] = []
    position_diagnostics: list[dict[str, Any]] = []
    for pos in open_ai:
        open_p = _safe_float(pos.get("open_price"))
        sl_p = _safe_float(pos.get("sl"))
        tp_p = _safe_float(pos.get("tp"))
        pos_type = str(pos.get("type", "")).upper()
        side = "BUY" if "BUY" in pos_type else "SELL"
        move_atr = 0.0
        if latest_atr > 0 and open_p > 0 and current_price > 0:
            raw_move = (current_price - open_p) if side == "BUY" else (open_p - current_price)
            move_atr = round(raw_move / latest_atr, 2)
        sanitized_inputs.append(
            {
                "ticket": int(pos.get("ticket", 0) or 0),
                "type": side,
                "order_class": "market",
                "lots": _safe_float(pos.get("lots")) or 0.01,
                "open_price": open_p,
                "sl": sl_p,
                "tp": tp_p,
                "profit": 0.0,
                "strategy": "ai_signal",
                "comment": str(pos.get("comment", "")),
            }
        )
        position_diagnostics.append(
            {
                "ticket": int(pos.get("ticket", 0) or 0),
                "side": side,
                "openPrice": open_p,
                "sl": sl_p,
                "tp": tp_p,
                "isBreakeven": bool(pos.get("is_breakeven", False)),
                "priceMoveInH1Atr": move_atr,
            }
        )

    for pend in pending_ai:
        sanitized_inputs.append(
            {
                "ticket": int(pend.get("ticket", 0) or 0),
                "type": str(pend.get("type", "")).upper(),
                "order_class": "pending",
                "lots": _safe_float(pend.get("lots")) or 0.01,
                "open_price": _safe_float(pend.get("open_price")),
                "sl": _safe_float(pend.get("sl")),
                "tp": _safe_float(pend.get("tp")),
                "profit": 0.0,
                "strategy": "ai_signal",
            }
        )

    mgr_out = evaluate_position_manager_commands(
        {
            "positions": sanitized_inputs,
            "h1Bars": enriched_h1,
            "currentAtr": latest_atr,
            "avgAtr": avg_atr,
            "currentPrice": current_price,
        }
    )
    advisories = [
        adv
        for adv in (mgr_out.get("advisories") or [])
        if "adverse_group_exit" not in str(adv.get("reason", ""))
    ]
    return {
        "ok": True,
        "symbol": getattr(ctx, "symbol", ""),
        "hasAiExposure": True,
        "currentPrice": round(current_price, 5) if current_price else 0.0,
        "h1Atr": round(latest_atr, 5) if latest_atr else 0.0,
        "openAiPositions": position_diagnostics,
        "pendingAiTickets": [int(p.get("ticket", 0) or 0) for p in pending_ai],
        "technicalAdvisories": advisories,
        "canProduceLiveCommands": False,
    }


# ---------------------------------------------------------------- 内置工具 10: preview_plan_validation


def _compute_rr_metrics(
    bias: str,
    zone_low: float,
    zone_high: float,
    sl: float,
    tp1: float,
    tp2: float,
) -> dict[str, Any]:
    if bias not in ("buy", "sell") or min(zone_low, zone_high, sl, tp1, tp2) <= 0 or zone_low > zone_high:
        return {}
    mid = (zone_low + zone_high) / 2.0
    if bias == "buy":
        mid_risk = mid - sl
        worst_risk = zone_high - sl
        mid_rr = (
            {"tp1": round((tp1 - mid) / mid_risk, 3), "tp2": round((tp2 - mid) / mid_risk, 3)}
            if mid_risk > 0
            else None
        )
        worst_rr = (
            {
                "tp1": round((tp1 - zone_high) / worst_risk, 3),
                "tp2": round((tp2 - zone_high) / worst_risk, 3),
            }
            if worst_risk > 0
            else None
        )
        max_valid_high = round(min((tp1 + sl) / 2.0, (tp2 + 1.5 * sl) / 2.5), 5)
        return {
            "midpointRr": mid_rr,
            "worstEdgeRr": worst_rr,
            "maxValidEntryZoneHigh": max_valid_high,
        }

    mid_risk = sl - mid
    worst_risk = sl - zone_low
    mid_rr = (
        {"tp1": round((mid - tp1) / mid_risk, 3), "tp2": round((mid - tp2) / mid_risk, 3)}
        if mid_risk > 0
        else None
    )
    worst_rr = (
        {
            "tp1": round((zone_low - tp1) / worst_risk, 3),
            "tp2": round((zone_low - tp2) / worst_risk, 3),
        }
        if worst_risk > 0
        else None
    )
    min_valid_low = round(max((tp1 + sl) / 2.0, (tp2 + 1.5 * sl) / 2.5), 5)
    return {
        "midpointRr": mid_rr,
        "worstEdgeRr": worst_rr,
        "minValidEntryZoneLow": min_valid_low,
    }


def _preview_plan_validation_handler(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    bias = str(args.get("bias") or "").strip().lower()
    zone_low = _safe_float(args.get("entry_zone_low"))
    zone_high = _safe_float(args.get("entry_zone_high"))
    sl = _safe_float(args.get("stop_loss"))
    tp1 = _safe_float(args.get("take_profit_1"))
    tp2 = _safe_float(args.get("take_profit_2"))
    inv = _safe_float(args.get("invalidation_price"))

    proposal: dict[str, Any] = {
        "bias": bias,
        "entry_zone_low": zone_low,
        "entry_zone_high": zone_high,
        "stop_loss": sl,
        "take_profit_1": tp1,
        "take_profit_2": tp2,
        "invalidation_price": inv if inv > 0 else None,
        "sl_basis": args.get("sl_basis"),
        "tp_basis": args.get("tp_basis"),
    }
    candidates: list[dict[str, Any]] = getattr(ctx, "candidate_structures", [])
    val_result = validate_strategy_plan(
        proposal,
        candidate_structures=candidates,
        strict_structure=bool(candidates),
    )

    symbol = str(getattr(ctx, "symbol", "") or "XAUUSD")
    profile = get_symbol_profile(symbol)
    current_price = _ctx_current_price(ctx)
    price_warnings: list[str] = []
    if current_price > 0 and not validate_price_matches_asset_class(current_price, profile):
        price_warnings.append("current_price_outside_asset_class_hint")
    if bias in ("buy", "sell") and current_price > 0:
        for field_name, val in (
            ("entry_zone_low", zone_low),
            ("entry_zone_high", zone_high),
            ("stop_loss", sl),
            ("take_profit_1", tp1),
            ("take_profit_2", tp2),
        ):
            if val > 0 and not validate_price_range(val, current_price, profile, field_name):
                price_warnings.append(f"{field_name}_outside_50pct_of_current_price")

    sp = getattr(ctx, "specialist_payload", None)
    market_ctx = getattr(ctx, "market_context", None) or {}
    live_map = getattr(ctx, "live_state", {}) or {}
    evidence_input = (
        sp
        if isinstance(sp, dict) and sp.get("indicators")
        else {
            "indicators": market_ctx.get("indicators", {}),
            "bars": getattr(ctx, "bars_by_tf", {}),
            "market": live_map.get("tick", {}),
            "market_status": live_map.get("account", {}),
        }
    )
    ledger = compute_evidence_support(evidence_input, symbol=symbol)
    groups = ledger.get("groups") or {}
    bull_sum = sum(
        float(c.get("support", 0) or 0)
        for g in groups.values()
        for c in (g.get("contributions") or [])
        if c.get("direction") == "bullish"
    )
    bear_sum = sum(
        float(c.get("support", 0) or 0)
        for g in groups.values()
        for c in (g.get("contributions") or [])
        if c.get("direction") == "bearish"
    )

    return {
        "ok": True,
        "wouldPass": bool(val_result["passed"]) and not price_warnings,
        "validationError": val_result.get("error"),
        "priceWarnings": price_warnings,
        "rrMetrics": _compute_rr_metrics(bias, zone_low, zone_high, sl, tp1, tp2),
        "registeredStructureCount": len(candidates),
        "evidenceSupport": {
            "totalScore": ledger.get("total", 0.0),
            "bullishSupport": round(bull_sum, 4),
            "bearishSupport": round(bear_sum, 4),
            "groupScores": {k: v.get("score", 0.0) for k, v in groups.items()},
            "warnings": ledger.get("warnings", []),
        },
    }


def create_default_strategy_tool_registry(
    skill_registry: StrategySkillRegistry,
) -> StrategyToolRegistry:
    """装配默认 ReAct 策略工具箱（load_skill + 谐波 + 阶梯闯关 + SMC + 缠论/波浪）。"""
    registry = StrategyToolRegistry()
    registry.register(
        StrategyToolSpec(
            name="load_skill",
            description=(
                "Load full methodology instructions (SKILL.md) for one or more on-demand strategy skills "
                "(e.g. harmonic-patterns, smc-structure, chanlun-wave). Can run in parallel with scan tools."
            ),
            parameters={
                "type": "object",
                "additionalProperties": False,
                "required": ["names"],
                "properties": {
                    "names": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": 1,
                        "maxItems": 4,
                        "description": "Skill names from the Available On-Demand Strategy Skills catalog.",
                    },
                },
            },
            handler=_make_load_skill_handler(skill_registry),
            max_calls_per_run=4,
        )
    )
    registry.register(
        StrategyToolSpec(
            name="scan_harmonic_patterns",
            description=(
                "Scan 11 completed and forming harmonic patterns (Gartley, Bat, Alt Bat, Butterfly, Crab, "
                "Deep Crab, Shark, Cypher, 5-0, Three Drives, AB=CD) across requested timeframes and "
                "register their PRZ/SL/TP/watershed structure IDs for plan submission."
            ),
            parameters={
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "timeframes": {
                        "type": "array",
                        "items": {"type": "string", "enum": ["D1", "H4", "H1", "M30"]},
                        "description": "Timeframes to scan (default: ['H4', 'H1', 'M30']).",
                    },
                    "include_completed": {
                        "type": "boolean",
                        "description": "Include completed harmonic patterns (default: true).",
                    },
                    "include_forming": {
                        "type": "boolean",
                        "description": "Include forming X-A-B-C patterns with projected PRZ (default: true).",
                    },
                    "zigzag_pcts": {
                        "type": "array",
                        "items": {"type": "number"},
                        "description": "Optional ZigZag reversal thresholds in percent (default: [0.8, 1.2, 2.5]).",
                    },
                },
            },
            handler=_scan_harmonic_handler,
            max_calls_per_run=2,
        )
    )
    registry.register(
        StrategyToolSpec(
            name="scan_smc_structure",
            description=(
                "Scan Smart Money Concepts (trend bias, BOS/CHoCH breaks, active unmitigated Order Blocks, "
                "unfilled FVGs, recent liquidity sweeps) and register SMC structure IDs for plan submission."
            ),
            parameters={
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "timeframes": {
                        "type": "array",
                        "items": {"type": "string", "enum": ["H4", "H1", "M30", "M15"]},
                        "description": "Timeframes to scan (default: ['H4', 'H1', 'M30']).",
                    },
                    "near_price_pct": {
                        "type": "number",
                        "description": "Proximity window in percent around current price (default: 3.0).",
                    },
                },
            },
            handler=_scan_smc_handler,
            max_calls_per_run=2,
        )
    )
    registry.register(
        StrategyToolSpec(
            name="scan_chanlun_wave",
            description=(
                "Scan detailed Chanlun structures (hubs ZG/ZD/GG/DD, strokes, fractals, hub breakout/3rd buy-sell "
                "position, stroke momentum hints) and Elliott Wave impulse/corrective counts with structure IDs."
            ),
            parameters={
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "timeframes": {
                        "type": "array",
                        "items": {"type": "string", "enum": ["D1", "H4", "H1", "M30"]},
                        "description": "Timeframes to scan (default: ['D1', 'H4', 'H1']).",
                    },
                },
            },
            handler=_scan_chanlun_wave_handler,
            max_calls_per_run=2,
        )
    )
    registry.register(
        StrategyToolSpec(
            name="scan_step_ladder",
            description=(
                "Compute local EA multi-resolution Volume Profile (POC, 70% VAH/VAL, HVN clusters, LVN vacuum zones) "
                "and bidirectional 3-step conditional ladders (gatePrice -> target zone, N-wave/Wave-1 "
                "Fibonacci extensions, Wave-4 pullback alert zone, full target zone) with registered structure IDs."
            ),
            parameters={
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "swing_timeframe": {
                        "type": "string",
                        "enum": ["H1", "H4"],
                        "description": "Primary swing timeframe for wave & macro volume profile (default: 'H1').",
                    },
                    "tactical_timeframe": {
                        "type": "string",
                        "enum": ["M5", "M15", "M30"],
                        "description": "Fine EA bar timeframe for near-term 4-day volume profile (default: 'M15').",
                    },
                },
            },
            handler=_scan_step_ladder_handler,
            max_calls_per_run=2,
        )
    )
    registry.register(
        StrategyToolSpec(
            name="scan_price_action_patterns",
            description=(
                "Scan regression trendline chart patterns (channels, rising/falling wedges, symmetrical/ascending/"
                "descending triangles) and 10 multi-bar candlestick reversal/continuation patterns, registering "
                "projected upper/lower trendline and breakout structure IDs."
            ),
            parameters={
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "timeframes": {
                        "type": "array",
                        "items": {"type": "string", "enum": ["D1", "H4", "H1", "M30", "M15"]},
                        "description": "Timeframes to scan (default: ['H4', 'H1', 'M30']).",
                    },
                    "lookback": {
                        "type": "integer",
                        "description": "Regression window in bars between 20 and 120 (default: 50).",
                    },
                },
            },
            handler=_scan_price_action_handler,
            max_calls_per_run=2,
        )
    )
    registry.register(
        StrategyToolSpec(
            name="scan_divergence_and_fibonacci",
            description=(
                "Scan multi-timeframe RSI & MACD divergences, Stochastic extreme crossovers, classic Pivot Points, "
                "institutional psychological round levels, and swing Fibonacci retracements (0.382-0.786) & "
                "extensions (1.272/1.618/2.0/2.618), registering all levels as candidate structure IDs."
            ),
            parameters={
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "timeframes": {
                        "type": "array",
                        "items": {"type": "string", "enum": ["D1", "H4", "H1", "M30"]},
                        "description": "Timeframes to scan (default: ['H4', 'H1', 'M30']).",
                    },
                    "swing_lookback": {
                        "type": "integer",
                        "description": "Swing window in bars between 20 and 150 (default: 60).",
                    },
                },
            },
            handler=_scan_divergence_fib_handler,
            max_calls_per_run=2,
        )
    )
    registry.register(
        StrategyToolSpec(
            name="scan_quant_strategy_signals",
            description=(
                "Run the deterministic multi-strategy quant engine (Pullback EMA+Fib, Breakout-Retest, Divergence, "
                "Bollinger two-step Breakout-Pyramid, SMC/Harmonic confluence score 0-10) in read-only mode."
            ),
            parameters={
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "include_logs": {
                        "type": "boolean",
                        "description": "Include per-strategy filter diagnostic logs (default: true).",
                    },
                },
            },
            handler=_scan_quant_signals_handler,
            max_calls_per_run=1,
        )
    )
    registry.register(
        StrategyToolSpec(
            name="diagnose_open_positions",
            description=(
                "Read-only technical diagnosis of active AI positions and pending tickets (breakeven eligibility, "
                "L1/L2 ATR profit-lock stage, momentum exhaustion, trend reversal, time decay) ignoring account "
                "floating PnL. Useful when deciding whether to keep or invalidate an active plan."
            ),
            parameters={
                "type": "object",
                "additionalProperties": False,
                "properties": {},
            },
            handler=_diagnose_open_positions_handler,
            max_calls_per_run=1,
        )
    )
    registry.register(
        StrategyToolSpec(
            name="preview_plan_validation",
            description=(
                "Dry-run a candidate buy/sell strategy plan before calling submit_strategy_plan: verifies structure "
                "ID references, geometry, exact midpoint & worst-edge R:R (with max/min valid entry zone bounds), "
                "and returns the deterministic 5-dimension evidence support ledger."
            ),
            parameters={
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "bias",
                    "entry_zone_low",
                    "entry_zone_high",
                    "stop_loss",
                    "take_profit_1",
                    "take_profit_2",
                    "sl_basis",
                    "tp_basis",
                ],
                "properties": {
                    "bias": {"type": "string", "enum": ["buy", "sell", "hold"]},
                    "entry_zone_low": {"type": "number"},
                    "entry_zone_high": {"type": "number"},
                    "stop_loss": {"type": "number"},
                    "take_profit_1": {"type": "number"},
                    "take_profit_2": {"type": "number"},
                    "invalidation_price": {"type": "number"},
                    "sl_basis": {"type": "string"},
                    "tp_basis": {"type": "string"},
                },
            },
            handler=_preview_plan_validation_handler,
            max_calls_per_run=3,
        )
    )
    return registry
