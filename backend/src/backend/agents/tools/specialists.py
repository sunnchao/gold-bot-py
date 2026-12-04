"""4 大专员只读工具封装（Spec §2.2 存量子分析器收编）。

将 technical / sr / risk / arbitration 4 个存量分析器绑定
`pi-ai` 快模型（`deepseek-v4.1-flash`，`thinking=disabled`），
封装为战略层 `pi-agent-core` 可并行调用的只读工具。

每个工具返回结构化 dict（无 SL/TP 公式点位，仅研判参考）。
"""

from __future__ import annotations

from typing import Any

from backend.agents.agents.mao_arbitrator import MaoArbitratorService
from backend.agents.agents.risk_manager import RiskManagerService
from backend.agents.agents.sr_analyst import SrAnalystService
from backend.agents.agents.technical_analyst import TechnicalAnalystService
from backend.agents.tools.pi_client import PiClient, PiClientConfig

__all__ = [
    "SPECIALIST_MODEL",
    "build_specialist_pi_client",
    "run_arbitration_specialist",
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
    """构建绑定快模型的 PiClient（thinking=disabled 由 pi-runtime 侧按模型映射下发）。"""
    config = PiClientConfig(
        base_url=base_url,
        main_model=SPECIALIST_MODEL,
        fallback_model=fallback_model,
    )
    if transport is not None:
        return PiClient(config, transport=transport)
    return PiClient(config)


async def run_technical_specialist(
    client: PiClient,
    payload: dict[str, Any],
    symbol: str,
) -> dict[str, Any]:
    """多周期指标共振（ADX/MACD/RSI/EMA）与趋势定性（只读研判）。"""
    service = TechnicalAnalystService(client)
    return await service.run(payload, symbol)


async def run_sr_specialist(
    client: PiClient,
    payload: dict[str, Any],
    symbol: str,
) -> dict[str, Any]:
    """结合计算好的关键位清洗并分级支撑阻力带（只读研判）。"""
    service = SrAnalystService(client)
    return await service.run(payload, symbol)


async def run_risk_specialist(
    client: PiClient,
    technical: dict[str, Any] | None,
    payload: dict[str, Any],
    symbol: str,
) -> dict[str, Any]:
    """账户净值、持仓敞口、事件黑窗与风险等级评估（不以 ATR 算点位）。"""
    service = RiskManagerService(client)
    return await service.run(technical, payload, symbol)


async def run_arbitration_specialist(
    client: PiClient,
    input_: dict[str, Any],
    symbol: str,
) -> dict[str, Any]:
    """道氏/波浪/缠论冲突信号归并与持仓/观望倾向评估（只读研判）。"""
    service = MaoArbitratorService(client)
    return await service.run(input_, symbol)
