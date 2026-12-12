"""战略剧本结构依据与双 R:R 验真器（Spec §6.2）。

validate_strategy_plan(plan, *, candidate_structures=None, strict_structure=False)
  → {"passed": bool, "error": str | None, "terminate": bool}

验收规则：
1. bias 为 buy/sell 时，sl_basis / tp_basis 必须非空；任何情况下不得含公式特征词。
2. 若提供 candidate_structures，sl_basis / tp_basis 须引用其中存在的候选结构槽位 ID。
3. 几何顺序：
   BUY  → 0 < SL < zone_low <= zone_high < TP1 < TP2（若含 invalidation_price 则 0 < inv <= zone_low）
   SELL → SL > zone_high >= zone_low > TP1 > TP2 > 0（若含 invalidation_price 则 inv >= zone_high）
4. 双重盈亏比硬门槛（同时校验区间中点与最不利边界双参考点）：
   TP1 R:R >= 1.0 且 TP2 R:R >= 1.5
"""

from __future__ import annotations

from typing import Any

__all__ = ["FORMULA_KEYWORDS", "validate_strategy_plan"]

FORMULA_KEYWORDS = ("ATR", "atr", "points", "点数", "约 ")

_TP1_MIN_RR = 1.0
_TP2_MIN_RR = 1.5


def validate_strategy_plan(
    plan: dict[str, Any],
    *,
    candidate_structures: list[dict[str, Any]] | None = None,
    strict_structure: bool = False,
) -> dict[str, Any]:
    """验真入口：通过返回 terminate=True，失败返回明确 error 供主帅自纠错。"""
    bias = str(plan.get("bias", "")).strip().lower()
    if bias not in ("buy", "sell", "hold"):
        return {
            "passed": False,
            "error": f"bias 非法 ({bias!r})，仅允许 'buy' / 'sell' / 'hold'",
            "terminate": False,
        }

    err = _check_basis(plan, bias=bias, candidate_structures=candidate_structures)
    if err:
        return {"passed": False, "error": err, "terminate": False}

    if bias == "hold":
        return {"passed": True, "error": None, "terminate": True}

    err = _check_geometry(plan, bias=bias, strict_structure=strict_structure)
    if err:
        return {"passed": False, "error": err, "terminate": False}

    err = _check_rr(plan, bias=bias)
    if err:
        return {"passed": False, "error": err, "terminate": False}

    return {"passed": True, "error": None, "terminate": True}


# ---------------------------------------------------------------- 1. 结构依据
def _check_basis(
    plan: dict[str, Any],
    *,
    bias: str,
    candidate_structures: list[dict[str, Any]] | None,
) -> str | None:
    valid_ids = [
        str(item.get("id", "")).strip()
        for item in (candidate_structures or [])
        if str(item.get("id", "")).strip()
    ]
    for field in ("sl_basis", "tp_basis"):
        value = plan.get(field)
        if value is None or not str(value).strip():
            if bias == "hold":
                continue
            return f"{field} 缺失或为空，必须明确引用候选结构槽位 ID 与对应价位"
        text = str(value).strip()
        for kw in FORMULA_KEYWORDS:
            if kw in text:
                return (
                    f"{field} 含公式特征词 {kw!r}，须改为结构槽位引用价位，"
                    "禁止 ATR 倍数、固定 points、相对描述等公式化表达"
                )
        if bias in ("buy", "sell") and valid_ids:
            if not any(struct_id in text for struct_id in valid_ids):
                sample = ", ".join(valid_ids[:8])
                return f"{field} 未引用合法候选结构槽位 ID（可选示例: {sample}）"
    return None


# ---------------------------------------------------------------- 2. 几何顺序
def _check_geometry(plan: dict[str, Any], *, bias: str, strict_structure: bool) -> str | None:
    zone_low = _to_float(plan.get("entry_zone_low"))
    zone_high = _to_float(plan.get("entry_zone_high"))
    sl = _to_float(plan.get("stop_loss"))
    tp1 = _to_float(plan.get("take_profit_1"))
    tp2 = _to_float(plan.get("take_profit_2"))
    inv_raw = plan.get("invalidation_price")
    inv = _to_float(inv_raw)

    if zone_low <= 0 or zone_high <= 0 or sl <= 0 or tp1 <= 0 or tp2 <= 0:
        return "buy/sell 剧本必须提供正值 entry_zone_low / entry_zone_high / stop_loss / take_profit_1 / take_profit_2"

    if zone_low > zone_high:
        return f"入场区 zone_low ({zone_low}) 必须 ≤ zone_high ({zone_high})"

    if bias == "buy":
        if not (sl < zone_low):
            return f"BUY 剧本 SL ({sl}) 必须 < 入场区下沿 ({zone_low})"
        if not (zone_high < tp1):
            return f"BUY 剧本 TP1 ({tp1}) 必须 > 入场区上沿 ({zone_high})"
        if not (tp1 < tp2):
            return f"TP2 ({tp2}) 必须 > TP1 ({tp1})"
        if strict_structure and inv <= 0:
            return "BUY 剧本必须提供正值 invalidation_price"
        if inv > 0 and inv > zone_low:
            return f"BUY 剧本 invalidation_price ({inv}) 必须 ≤ 入场区下沿 ({zone_low})"
    else:  # sell
        if not (sl > zone_high):
            return f"SELL 剧本 SL ({sl}) 必须 > 入场区上沿 ({zone_high})"
        if not (zone_low > tp1):
            return f"SELL 剧本 TP1 ({tp1}) 必须 < 入场区下沿 ({zone_low})"
        if not (tp1 > tp2):
            return f"TP2 ({tp2}) 必须 < TP1 ({tp1})"
        if strict_structure and inv <= 0:
            return "SELL 剧本必须提供正值 invalidation_price"
        if inv > 0 and inv < zone_high:
            return f"SELL 剧本 invalidation_price ({inv}) 必须 ≥ 入场区上沿 ({zone_high})"

    gate_mode_raw = plan.get("gate_trigger_mode")
    if gate_mode_raw is not None and str(gate_mode_raw).strip():
        gate_mode = str(gate_mode_raw).strip().lower()
        if gate_mode not in ("touch", "close_beyond"):
            return f"gate_trigger_mode 非法 ({gate_mode_raw!r})，仅允许 'touch' 或 'close_beyond'"

    gate_raw = plan.get("gate_trigger_price")
    if gate_raw is not None:
        gate = _to_float(gate_raw)
        if gate <= 0:
            return "gate_trigger_price 若提供则必须为正数"
        if bias == "buy" and not (sl < gate < tp1):
            return f"BUY 剧本 gate_trigger_price ({gate}) 必须位于 SL ({sl}) 与 TP1 ({tp1}) 之间"
        if bias == "sell" and not (tp1 < gate < sl):
            return f"SELL 剧本 gate_trigger_price ({gate}) 必须位于 TP1 ({tp1}) 与 SL ({sl}) 之间"
    return None


# ---------------------------------------------------------------- 3. 双 R:R 验真
def _check_rr(plan: dict[str, Any], *, bias: str) -> str | None:
    zone_low = _to_float(plan.get("entry_zone_low"))
    zone_high = _to_float(plan.get("entry_zone_high"))
    sl = _to_float(plan.get("stop_loss"))
    tp1 = _to_float(plan.get("take_profit_1"))
    tp2 = _to_float(plan.get("take_profit_2"))

    midpoint = (zone_low + zone_high) / 2.0
    worst_entry = zone_high if bias == "buy" else zone_low

    for label, entry in (("中点", midpoint), ("最不利入场边界", worst_entry)):
        if bias == "buy":
            risk = entry - sl
            rr1 = (tp1 - entry) / risk if risk > 0 else 0.0
            rr2 = (tp2 - entry) / risk if risk > 0 else 0.0
        else:
            risk = sl - entry
            rr1 = (entry - tp1) / risk if risk > 0 else 0.0
            rr2 = (entry - tp2) / risk if risk > 0 else 0.0

        if risk <= 0:
            return f"{bias.upper()} 剧本{label}风险值 ({risk}) <= 0，点位无效"
        if rr1 < _TP1_MIN_RR:
            return (
                f"TP1 R:R ({rr1:.3f}) < {_TP1_MIN_RR}（{label} {entry}，"
                f"SL {sl}，TP1 {tp1}）"
            )
        if rr2 < _TP2_MIN_RR:
            return (
                f"TP2 R:R ({rr2:.3f}) < {_TP2_MIN_RR}（{label} {entry}，"
                f"SL {sl}，TP2 {tp2}）"
            )
    return None


def _to_float(value: Any) -> float:
    try:
        if value is None or isinstance(value, bool):
            return 0.0
        return float(value)
    except (TypeError, ValueError):
        return 0.0
