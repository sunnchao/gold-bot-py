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
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any

from backend.agents.agents._support import analyze_chanlun, analyze_elliott_wave
from backend.agents.config.symbol_profile import get_symbol_profile
from backend.services.strategy.skills_registry import StrategySkillRegistry
from backend.trading_core.harmonic.detector import detect_forming_patterns, detect_patterns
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
    return registry
