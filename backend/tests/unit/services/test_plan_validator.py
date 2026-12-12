"""Phase 3 验收：战略剧本结构依据与双 R:R 验真器（Spec §6.2）

验收标准：
- sl_basis / tp_basis 必须非空
- 文本中一旦出现 "ATR"、"points"、"点数"、"约 " 等公式特征词 → 直接拒收
- 双重盈亏比硬门槛（入场区间中点与最不利边界双参考点）：
  TP1 R:R >= 1.0 且 TP2 R:R >= 1.5 必须同时满足
- 几何顺序：BUY 时 SL < entry_zone_low <= entry_zone_high < TP1 < TP2
- 校验通过 → terminate: true；失败 → 明确错误原因（供主帅修正重交）

当前状态：backend/services/strategy/validator.py 尚不存在 — 所有测试均 FAIL，
直到 Phase 3 实现完成。
"""

from __future__ import annotations

import pytest


def _valid_buy_plan(**overrides) -> dict:
    """构造满足双 R:R 门槛的 BUY 剧本。

    入场区 2990–3010（中点 3000，最不利边界 3010）：
    SL=2970 → 风险 30（中点）/ 40（最不利）
    TP1=3060 → 回报 60 / 50  → R:R 2.0 / 1.25
    TP2=3120 → 回报 120 / 110 → R:R 4.0 / 2.75
    """
    plan = {
        "bias": "buy",
        "entry_zone_low": 2990.0,
        "entry_zone_high": 3010.0,
        "stop_loss": 2970.0,
        "take_profit_1": 3060.0,
        "take_profit_2": 3120.0,
        "invalidation_price": 2960.0,
        "sl_basis": "swing_low_S3 @ 2970.0 推进波摆动极值",
        "tp_basis": "resistance_R2 @ 3060.0 对手结构目标",
        "confidence": 78,
        "allowed_order_types": ["MARKET", "BUY_LIMIT", "BUY_STOP"],
    }
    plan.update(overrides)
    return plan


def _valid_sell_plan(**overrides) -> dict:
    """构造满足双 R:R 门槛的 SELL 剧本。

    入场区 3050–3070（中点 3060，最不利边界 3050）：
    SL=3090 → 风险 30（中点）/ 40（最不利）
    TP1=3000 → 回报 60 / 50
    TP2=2940 → 回报 120 / 110
    """
    plan = {
        "bias": "sell",
        "entry_zone_low": 3050.0,
        "entry_zone_high": 3070.0,
        "stop_loss": 3090.0,
        "take_profit_1": 3000.0,
        "take_profit_2": 2940.0,
        "invalidation_price": 3100.0,
        "sl_basis": "swing_high_S1 @ 3090.0 推进波摆动极值",
        "tp_basis": "support_R1 @ 3000.0 对手结构目标",
        "confidence": 72,
        "allowed_order_types": ["MARKET", "SELL_LIMIT", "SELL_STOP"],
    }
    plan.update(overrides)
    return plan


# ── 模块存在性 ─────────────────────────────────────────────────────────────────

def test_validator_module_exists() -> None:
    """validate_strategy_plan 必须存在，否则 Phase 3 未实现。"""
    from backend.services.strategy.validator import validate_strategy_plan  # type: ignore[import]

    assert callable(validate_strategy_plan)


# ── 合法剧本通过 ──────────────────────────────────────────────────────────────

def test_valid_buy_plan_passes() -> None:
    from backend.services.strategy.validator import validate_strategy_plan  # type: ignore[import]

    result = validate_strategy_plan(_valid_buy_plan())
    assert result["passed"] is True, f"合法 BUY 剧本应通过验真，error={result.get('error')}"
    assert result["terminate"] is True


def test_valid_sell_plan_passes() -> None:
    from backend.services.strategy.validator import validate_strategy_plan  # type: ignore[import]

    result = validate_strategy_plan(_valid_sell_plan())
    assert result["passed"] is True, f"合法 SELL 剧本应通过验真，error={result.get('error')}"


# ── sl_basis / tp_basis 非空 ──────────────────────────────────────────────────

def test_empty_sl_basis_rejected() -> None:
    from backend.services.strategy.validator import validate_strategy_plan  # type: ignore[import]

    result = validate_strategy_plan(_valid_buy_plan(sl_basis=""))
    assert result["passed"] is False
    assert "sl_basis" in result["error"].lower() or "结构" in result["error"]


def test_missing_tp_basis_rejected() -> None:
    from backend.services.strategy.validator import validate_strategy_plan  # type: ignore[import]

    plan = _valid_buy_plan()
    del plan["tp_basis"]
    result = validate_strategy_plan(plan)
    assert result["passed"] is False


# ── 公式特征词拒收（Spec §6.2 §3） ───────────────────────────────────────────

@pytest.mark.parametrize("keyword", ["ATR", "atr", "points", "点数", "约 "])
def test_formula_keyword_in_sl_basis_rejected(keyword: str) -> None:
    from backend.services.strategy.validator import validate_strategy_plan  # type: ignore[import]

    result = validate_strategy_plan(_valid_buy_plan(sl_basis=f"止损 {keyword} 推导 2970.0"))
    assert result["passed"] is False, f"sl_basis 含公式特征词 {keyword!r} 须拒收"


@pytest.mark.parametrize("keyword", ["ATR", "atr", "points", "点数", "约 "])
def test_formula_keyword_in_tp_basis_rejected(keyword: str) -> None:
    from backend.services.strategy.validator import validate_strategy_plan  # type: ignore[import]

    result = validate_strategy_plan(_valid_buy_plan(tp_basis=f"止盈 {keyword} 推导 3060.0"))
    assert result["passed"] is False, f"tp_basis 含公式特征词 {keyword!r} 须拒收"


# ── TP1 R:R >= 1.0 门槛 ──────────────────────────────────────────────────────

def test_tp1_rr_below_1_at_midpoint_rejected() -> None:
    """TP1 中点 R:R < 1.0 → 拒收。

    入场区 2990–3010（中点 3000）：SL=2970（风险 30），TP1=3025（回报 25）→ R:R 0.83。
    """
    from backend.services.strategy.validator import validate_strategy_plan  # type: ignore[import]

    result = validate_strategy_plan(_valid_buy_plan(take_profit_1=3025.0, take_profit_2=3120.0))
    assert result["passed"] is False
    assert "1.0" in result["error"] or "TP1" in result["error"] or "R:R" in result["error"].upper()


def test_tp1_rr_below_1_at_worst_boundary_rejected() -> None:
    """TP1 最不利边界 R:R < 1.0 → 拒收。

    入场区 2990–3010（最不利 3010）：SL=2970（风险 40），TP1=3049（回报 39）→ 边界 R:R 0.975。
    中点 R:R = 49/30 = 1.63（通过），但边界不通过。
    """
    from backend.services.strategy.validator import validate_strategy_plan  # type: ignore[import]

    result = validate_strategy_plan(_valid_buy_plan(take_profit_1=3049.0, take_profit_2=3120.0))
    assert result["passed"] is False, "最不利边界 R:R < 1.0 须拒收"


def test_tp1_rr_exactly_1_at_worst_boundary_passes() -> None:
    """TP1 最不利边界 R:R == 1.0（边界值）→ 通过。

    最不利 3010：SL=2970（风险 40），TP1=3050（回报 40）→ R:R 1.0 恰好达标。
    """
    from backend.services.strategy.validator import validate_strategy_plan  # type: ignore[import]

    result = validate_strategy_plan(_valid_buy_plan(take_profit_1=3050.0, take_profit_2=3120.0))
    assert result["passed"] is True, "R:R == 1.0 恰好达标应通过（>= 1.0）"


# ── TP2 R:R >= 1.5 门槛 ──────────────────────────────────────────────────────

def test_tp2_rr_below_15_rejected() -> None:
    """TP2 最不利边界 R:R < 1.5 → 拒收。

    最不利 3010：SL=2970（风险 40），TP2=3069（回报 59）→ R:R 1.475 < 1.5。
    TP1=3050（边界 R:R 1.0，通过）。
    """
    from backend.services.strategy.validator import validate_strategy_plan  # type: ignore[import]

    result = validate_strategy_plan(_valid_buy_plan(take_profit_1=3050.0, take_profit_2=3069.0))
    assert result["passed"] is False
    assert "1.5" in result["error"] or "TP2" in result["error"] or "R:R" in result["error"].upper()


def test_tp2_rr_exactly_15_at_worst_boundary_passes() -> None:
    """TP2 最不利边界 R:R == 1.5（边界值）→ 通过。

    最不利 3010：SL=2970（风险 40），TP2=3070（回报 60）→ R:R 1.5 恰好达标。
    """
    from backend.services.strategy.validator import validate_strategy_plan  # type: ignore[import]

    result = validate_strategy_plan(_valid_buy_plan(take_profit_1=3050.0, take_profit_2=3070.0))
    assert result["passed"] is True, "R:R == 1.5 恰好达标应通过（>= 1.5）"


# ── 几何顺序校验 ──────────────────────────────────────────────────────────────

def test_buy_geometry_sl_above_zone_rejected() -> None:
    """BUY 剧本 SL 不得高于入场区下沿（几何顺序违规）。"""
    from backend.services.strategy.validator import validate_strategy_plan  # type: ignore[import]

    result = validate_strategy_plan(_valid_buy_plan(stop_loss=2995.0))
    assert result["passed"] is False


def test_buy_geometry_tp1_below_zone_rejected() -> None:
    """BUY 剧本 TP1 不得低于入场区上沿。"""
    from backend.services.strategy.validator import validate_strategy_plan  # type: ignore[import]

    result = validate_strategy_plan(_valid_buy_plan(take_profit_1=3005.0, take_profit_2=3120.0))
    assert result["passed"] is False


def test_buy_geometry_tp2_below_tp1_rejected() -> None:
    """TP2 不得低于 TP1。"""
    from backend.services.strategy.validator import validate_strategy_plan  # type: ignore[import]

    result = validate_strategy_plan(_valid_buy_plan(take_profit_1=3060.0, take_profit_2=3040.0))
    assert result["passed"] is False


def test_gate_trigger_price_and_mode_validation() -> None:
    """前置闯关门禁 gate_trigger_price 须位于 SL 与 TP1 之间，mode 仅限 touch / close_beyond。"""
    from backend.services.strategy.validator import validate_strategy_plan

    ok_buy = validate_strategy_plan(
        _valid_buy_plan(gate_trigger_price=3012.0, gate_trigger_mode="touch")
    )
    assert ok_buy["passed"] is True

    ok_sell = validate_strategy_plan(
        _valid_sell_plan(gate_trigger_price=3048.0, gate_trigger_mode="close_beyond")
    )
    assert ok_sell["passed"] is True

    bad_mode = validate_strategy_plan(
        _valid_buy_plan(gate_trigger_price=3012.0, gate_trigger_mode="invalid_mode")
    )
    assert bad_mode["passed"] is False
    assert "gate_trigger_mode" in bad_mode["error"]

    bad_buy_gate = validate_strategy_plan(
        _valid_buy_plan(gate_trigger_price=3065.0)  # >= TP1 (3060)
    )
    assert bad_buy_gate["passed"] is False
    assert "gate_trigger_price" in bad_buy_gate["error"]

    bad_sell_gate = validate_strategy_plan(
        _valid_sell_plan(gate_trigger_price=3095.0)  # >= SL (3090)
    )
    assert bad_sell_gate["passed"] is False
    assert "gate_trigger_price" in bad_sell_gate["error"]
