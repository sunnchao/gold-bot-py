"""3 大专员只读工具封装（Spec §2.2 存量子分析器收编）。

将 technical / sr / risk 3 个存量分析器绑定
`pi-ai` 快模型（`deepseek-v4.1-flash`，`thinking=disabled`），
封装为战略层 `pi-agent-core` 可并行调用的只读工具。

每个工具返回结构化 dict（无 SL/TP 公式点位，仅研判参考）。
"""

from __future__ import annotations

from typing import Any

from backend.agents.agents.risk_manager import RiskManagerService
from backend.agents.agents.sr_analyst import SrAnalystService
from backend.agents.agents.technical_analyst import TechnicalAnalystService
from backend.agents.tools.pi_client import PiClient, PiClientConfig

__all__ = [
    "SPECIALIST_MODEL",
    "build_specialist_pi_client",
    "run_risk_specialist",
    "run_sr_specialist",
    "run_technical_specialist",
]

SPECIALIST_MODEL = "deepseek-v4.1-flash"


def build_specialist_pi_client(
    base_url: str,
    fallback_model: str | None = None,
    transport: Any = None,
) -> PiClient:
    """构建绑定快模型的 PiClient（显式下发 thinking=disabled，避免冗余深度推理延迟）。"""
    config = PiClientConfig(
        base_url=base_url,
        main_model=SPECIALIST_MODEL,
        fallback_model=fallback_model,
        thinking_disabled=True,
    )
    if transport is not None:
        return PiClient(config, transport=transport)
    return PiClient(config)


def _sanitize_specialist_advisory(result: dict[str, Any]) -> dict[str, Any]:
    """标记专员输出为只读研判参考，剥离未在 candidate_structures 注册的裸公式 SL/TP 点位，
    防止战略层误引被 validator 422 拒单。
    """
    if not isinstance(result, dict):
        return {"advisory_only": True, "summary": str(result)}
    cleaned = dict(result)
    for forbidden_key in ("suggestedSL", "suggestedTP", "suggested_sl", "suggested_tp", "stopLoss", "takeProfit"):
        cleaned.pop(forbidden_key, None)
    cleaned["advisory_only"] = True
    cleaned["price_anchor_notice"] = (
        "Specialist outputs are qualitative advisory only; "
        "always pick SL/TP strictly from registered candidate_structures IDs."
    )
    return cleaned


async def run_technical_specialist(
    client: PiClient,
    payload: dict[str, Any],
    symbol: str,
) -> dict[str, Any]:
    """多周期指标共振（ADX/MACD/RSI/EMA）与趋势定性（只读研判）。"""
    service = TechnicalAnalystService(client)
    return _sanitize_specialist_advisory(await service.run(payload, symbol))


async def run_sr_specialist(
    client: PiClient,
    payload: dict[str, Any],
    symbol: str,
) -> dict[str, Any]:
    """结合计算好的关键位清洗并分级支撑阻力带（只读研判）。"""
    service = SrAnalystService(client)
    return _sanitize_specialist_advisory(await service.run(payload, symbol))


async def run_risk_specialist(
    client: PiClient,
    technical: dict[str, Any] | None,
    payload: dict[str, Any],
    symbol: str,
) -> dict[str, Any]:
    """账户余额、持仓敞口、事件黑窗与风险等级评估（不以 ATR 算点位）。"""
    service = RiskManagerService(client)
    return _sanitize_specialist_advisory(await service.run(technical, payload, symbol))
