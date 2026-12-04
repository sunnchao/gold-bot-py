"""Phase 0 验收守卫：专员系统提示词去 ATR 公式化改造（Spec §2.2）

验收标准：
- technical_analyst / risk_manager / mao_arbitrator 的 build_system_prompt 输出中
  彻底删除 "Suggested SL: N× ATR" / "Suggested TP: N× ATR" 等公式推导止损止盈指令
- ATR 作为行情指标数据值（如 RSI=X, ATR=Y）仍可出现在上下文构建函数中
- ±50% 价格校验约束必须保留（technical_analyst）
- 中英双语输出约束必须保留

当前状态：technical_analyst(L57-58)、risk_manager(L58-59, L131-132)、
mao_arbitrator(L63-64) 仍含公式指令——以下测试会 FAIL，直到 §2.2 清洗完成。
"""

from __future__ import annotations

import re

from backend.agents.agents._support import get_symbol_profile
from backend.agents.agents.mao_arbitrator import build_system_prompt as mao_sys
from backend.agents.agents.risk_manager import build_system_prompt as rm_sys
from backend.agents.agents.technical_analyst import build_system_prompt as ta_sys

# "Suggested SL/TP" 行内出现 ATR 计量单位的公式化模式（× 或 x 乘号均匹配）
_ATR_FORMULA_RE = re.compile(r"Suggested\s+(SL|TP)[^\n]*ATR", re.IGNORECASE)

PROFILE = get_symbol_profile("XAUUSD")


# ── technical_analyst ──────────────────────────────────────────────────────────

def test_technical_analyst_system_prompt_has_no_atr_sl_formula() -> None:
    """移除 'Suggested SL: N× ATR' 指令。"""
    prompt = ta_sys(PROFILE)
    assert not _ATR_FORMULA_RE.search(prompt), (
        "technical_analyst 系统提示词仍含 ATR 公式化 SL 指令，须按 Spec §2.2 删除"
    )


def test_technical_analyst_system_prompt_has_no_atr_tp_formula() -> None:
    """移除 'Suggested TP: N× ATR' 指令。"""
    prompt = ta_sys(PROFILE)
    assert "Suggested TP" not in prompt or "ATR" not in prompt.split("Suggested TP")[1].split("\n")[0], (
        "technical_analyst 系统提示词仍含 ATR 公式化 TP 指令，须按 Spec §2.2 删除"
    )


def test_technical_analyst_preserves_price_validation_rule() -> None:
    """±50% 价格校验约束必须保留（Spec §6.2 规则 §2.2 保留条款）。"""
    prompt = ta_sys(PROFILE)
    assert "±50%" in prompt or "50%" in prompt, "±50% 价格校验规则不得删除"


def test_technical_analyst_preserves_bilingual_output_rule() -> None:
    """中英双语输出约束必须保留。"""
    prompt = ta_sys(PROFILE)
    assert "bilingual" in prompt.lower() or "Chinese" in prompt, "双语输出约束不得删除"


# ── risk_manager ───────────────────────────────────────────────────────────────

def test_risk_manager_system_prompt_has_no_atr_sl_formula() -> None:
    """移除 risk_manager SYMBOL CHARACTERISTICS 段和 semi-static 段中所有 ATR 公式指令。"""
    prompt = rm_sys(PROFILE)
    assert not _ATR_FORMULA_RE.search(prompt), (
        "risk_manager 系统提示词仍含 ATR 公式化 SL/TP 指令，须按 Spec §2.2 删除"
    )


def test_risk_manager_preserves_absolute_price_output_format() -> None:
    """'Suggested SL: <absolute price number>' 输出格式模板必须保留（非公式）。"""
    prompt = rm_sys(PROFILE)
    # 输出格式模板不含 ATR — 本行应通过
    output_fmt_lines = [line for line in prompt.splitlines() if "Suggested SL:" in line]
    for line in output_fmt_lines:
        assert "ATR" not in line, f"输出格式模板行意外仍含 ATR: {line!r}"


# ── mao_arbitrator ─────────────────────────────────────────────────────────────

def test_mao_arbitrator_system_prompt_has_no_atr_sl_tp_formula() -> None:
    """移除 mao_arbitrator SYMBOL CHARACTERISTICS 中 ATR 公式化 SL/TP 指令。"""
    prompt = mao_sys(PROFILE)
    assert not _ATR_FORMULA_RE.search(prompt), (
        "mao_arbitrator 系统提示词仍含 ATR 公式化 SL/TP 指令，须按 Spec §2.2 删除"
    )


def test_mao_arbitrator_preserves_price_precision_rule() -> None:
    """价格精度约束（price_precision decimal places）必须保留。"""
    prompt = mao_sys(PROFILE)
    assert "decimal places" in prompt or "precision" in prompt.lower(), (
        "mao_arbitrator 价格精度约束不得删除"
    )
