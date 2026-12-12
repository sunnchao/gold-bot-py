"""战略层 Skills 注册表、ReAct 策略工具插件与待形成谐波检测测试。"""

from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from backend.agents.tools.pi_client import PiClient, PiClientConfig
from backend.persistence.store import EaStore, create_in_memory_store
from backend.services.strategy.htf_cache import HtfStructureRefreshService
from backend.services.strategy.internal_routes import create_pi_internal_router
from backend.services.strategy.plan_cache import StrategyPlanStateManager
from backend.services.strategy.service import (
    StrategicReviewService,
    build_market_regime_summary,
)
from backend.services.strategy.skills_registry import StrategySkillRegistry, parse_skill_markdown
from backend.services.strategy.tool_registry import (
    StrategyToolRegistry,
    StrategyToolSpec,
    create_default_strategy_tool_registry,
)
from backend.trading_core.harmonic.detector import detect_forming_patterns
from backend.trading_core.step_ladder.detector import build_step_ladder, compute_volume_profile


@pytest.fixture
async def store() -> AsyncIterator[EaStore]:
    inst = create_in_memory_store()
    yield inst
    await inst.close()


def _interpolate_swing_bars(pivots: list[tuple[int, float]], *, spread: float = 2.0) -> list[dict[str, Any]]:
    """按给定拐点序列构造平滑 OHLC K 线，用于确定性验证谐波/SMC/缠论扫描。"""
    bars: list[dict[str, Any]] = []
    base_ts = int(time.time()) - 400 * 3600
    for seg_idx in range(len(pivots) - 1):
        i0, p0 = pivots[seg_idx]
        i1, p1 = pivots[seg_idx + 1]
        steps = max(1, i1 - i0)
        start_step = 0 if seg_idx == 0 else 1
        for step in range(start_step, steps + 1):
            frac = step / steps
            price = p0 + (p1 - p0) * frac
            idx = i0 + step
            is_pivot = step == 0 or step == steps
            hi = price if is_pivot and p1 >= p0 else price + spread
            lo = price if is_pivot and p1 <= p0 else price - spread
            if step == 0 and seg_idx == 0:
                hi = max(price, p0)
                lo = min(price, p0)
            if step == steps:
                # 精确命中拐点极值
                hi = max(hi, p1) if p1 >= p0 else price + spread * 0.5
                lo = min(lo, p1) if p1 <= p0 else price - spread * 0.5
                if p1 >= p0:
                    hi = p1
                else:
                    lo = p1
            bars.append(
                {
                    "time": base_ts + idx * 3600,
                    "open": round(price, 2),
                    "high": round(hi, 2),
                    "low": round(lo, 2),
                    "close": round(price, 2),
                    "volume": 100 + idx,
                }
            )
    return bars


def _gold_forming_harmonic_bars() -> list[dict[str, Any]]:
    """复现实盘 H1 黄金结构：X=3831.79 → A=3641.44 → B=3739.99 → C=3683.35 → 现价 ~3731.94。"""
    pivots = [
        (0, 3750.0),
        (8, 3854.0),
        (14, 3754.08),
        (22, 3831.79),  # X (Bearish Bat)
        (36, 3641.44),  # A (Bearish Bat) / X (Bullish Gartley)
        (44, 3739.99),  # B (Bearish Bat) / A (Bullish Gartley)
        (50, 3683.35),  # C (Bearish Bat) / B (Bullish Gartley)
        (56, 3731.94),  # live high / C candidate (Bullish Gartley)
    ]
    bars = _interpolate_swing_bars(pivots, spread=1.5)
    # 末尾收在 3730.56，保持高点 3731.94
    bars[-1]["high"] = 3731.94
    bars[-1]["close"] = 3730.56
    return bars


def test_detect_forming_patterns_finds_bearish_bat_and_bullish_gartley() -> None:
    bars = _gold_forming_harmonic_bars()
    forming = detect_forming_patterns(bars, "H1", current_price=3730.56)
    assert forming, "应当检测到待形成谐波形态"

    bat = next((p for p in forming if p["type"] == "bat" and p["direction"] == "bearish"), None)
    assert bat is not None
    assert bat["cConfirmed"] is True
    assert bat["stage"] == "cd_leg"
    assert 3808.0 <= bat["przLow"] <= 3809.5
    assert 3809.5 <= bat["przHigh"] <= 3811.0
    assert bat["abcdConfluence"] == "1.272 AB=CD"
    assert bat["stopLoss"] > bat["przHigh"]
    assert bat["target1"] < bat["przLow"]

    gartley = next((p for p in forming if p["type"] == "gartley" and p["direction"] == "bullish"), None)
    assert gartley is not None
    assert gartley["cConfirmed"] is False
    assert gartley["stage"] == "awaiting_c_confirm"
    assert 3659.0 <= gartley["przLow"] <= 3661.0
    assert 3661.5 <= gartley["przHigh"] <= 3663.5
    assert gartley["stopLoss"] < gartley["przLow"]
    assert gartley["target1"] > gartley["przHigh"]


def test_detect_forming_patterns_skips_already_pierced_prz() -> None:
    bars = _gold_forming_harmonic_bars()
    # 模拟价格已经暴冲超过 3815 击穿看空蝙蝠 PRZ (3808-3810)
    bars.append({"open": 3730.0, "high": 3820.0, "low": 3728.0, "close": 3818.0})
    forming = detect_forming_patterns(bars, "H1", current_price=3818.0)
    assert not any(
        p["type"] == "bat" and p["direction"] == "bearish" and p["xPrice"] == 3831.79
        for p in forming
    )


def test_skill_registry_loads_builtin_and_supports_override_and_symbol_filter(tmp_path: Path) -> None:
    reg = StrategySkillRegistry()
    names = [s.name for s in reg.list_skills()]
    assert names == [
        "strategic-framework",
        "playbook-forex-energy",
        "playbook-metals",
        "playbook-us100",
        "harmonic-patterns",
        "step-ladder",
        "smc-structure",
        "divergence-fibonacci",
        "price-action-patterns",
        "chanlun-wave",
        "quant-confluence",
    ]

    # 按品种隔离验证：每个品种只命中自己的专属 Playbook，零跨品种污染
    gold_always = [s.name for s in reg.list_skills(symbol="GOLDM#", mode="always")]
    assert gold_always == ["strategic-framework", "playbook-metals"]

    us100_always = [s.name for s in reg.list_skills(symbol="US100Cash#", mode="always")]
    assert us100_always == ["strategic-framework", "playbook-us100"]

    fx_always = [s.name for s in reg.list_skills(symbol="GBPJPY#", mode="always")]
    assert fx_always == ["strategic-framework", "playbook-forex-energy"]

    oil_always = [s.name for s in reg.list_skills(symbol="USOILCash#", mode="always")]
    assert oil_always == ["strategic-framework", "playbook-forex-energy"]

    appendix = reg.render_strategic_appendix(symbol="GOLDM#", timeframe="H1")
    assert "## Skill: strategic-framework" in appendix
    assert "## Skill: playbook-metals" in appendix
    assert "playbook-us100" not in appendix
    assert "## Available On-Demand Strategy Skills" in appendix
    for skill_name in (
        "harmonic-patterns",
        "step-ladder",
        "smc-structure",
        "divergence-fibonacci",
        "price-action-patterns",
        "chanlun-wave",
        "quant-confluence",
    ):
        assert f"`{skill_name}`" in appendix

    enabled_tools = reg.enabled_tool_names(symbol="GOLDM#", timeframe="H1")
    assert enabled_tools == [
        "load_skill",
        "diagnose_open_positions",
        "preview_plan_validation",
        "scan_harmonic_patterns",
        "scan_step_ladder",
        "scan_smc_structure",
        "scan_divergence_and_fibonacci",
        "scan_price_action_patterns",
        "scan_chanlun_wave",
        "scan_quant_strategy_signals",
    ]
    assert len(enabled_tools) <= 16

    # 外部覆盖目录：新增仅针对 US100 的技能并覆盖内置 harmonic-patterns 描述
    us100_dir = tmp_path / "us100-playbook"
    us100_dir.mkdir()
    (us100_dir / "SKILL.md").write_text(
        "---\n"
        "name: us100-playbook\n"
        "description: 纳指美盘专项\n"
        "mode: on_demand\n"
        "symbols: [US100]\n"
        "priority: 15\n"
        "---\n"
        "# US100 规则\n",
        encoding="utf-8",
    )
    override_harm = tmp_path / "harmonic-patterns"
    override_harm.mkdir()
    (override_harm / "SKILL.md").write_text(
        "---\n"
        "name: harmonic-patterns\n"
        "description: 自定义谐波覆盖版\n"
        "mode: on_demand\n"
        "tools: [scan_harmonic_patterns]\n"
        "---\n"
        "Body\n",
        encoding="utf-8",
    )

    custom_reg = StrategySkillRegistry(extra_dir=tmp_path)
    gold_names = [s.name for s in custom_reg.list_skills(symbol="GOLDM#")]
    us100_names = [s.name for s in custom_reg.list_skills(symbol="US100Cash#")]
    assert "us100-playbook" not in gold_names
    assert "us100-playbook" in us100_names
    harm_skill = custom_reg.get_skill("harmonic-patterns")
    assert harm_skill is not None and harm_skill.description == "自定义谐波覆盖版"

    parsed = parse_skill_markdown("---\nname: demo\ntools:\n  - a\n  - b\n---\nHello", fallback_name="fb")
    assert parsed.tools == ("a", "b")
    assert parsed.body == "Hello"


def test_tool_registry_blocks_order_tool_names() -> None:
    reg = StrategyToolRegistry()
    with pytest.raises(ValueError, match="order"):
        reg.register(
            StrategyToolSpec(
                name="submit_order_now",
                description="bad",
                parameters={"type": "object", "properties": {}},
                handler=lambda _ctx, _args: {},
            )
        )


async def test_internal_strategy_tools_register_structures_and_pass_validator(store: EaStore) -> None:
    bars_h1 = _gold_forming_harmonic_bars()
    for tf in ("D1", "H4", "H1", "M30", "M15"):
        await store.upsert_market_bars("acc-1", "GOLDM#", tf, bars_h1)
    await store.save_tick(
        {"account_id": "acc-1", "symbol": "GOLDM#", "bid": 3730.56, "ask": 3730.89, "spread": 33.0}
    )
    await store.save_heartbeat(
        {
            "account_id": "acc-1",
            "balance": 10000.0,
            "equity": 10000.0,
            "market_open": True,
            "is_trade_allowed": True,
        }
    )

    state_mgr = StrategyPlanStateManager(store)
    htf = HtfStructureRefreshService(store)
    s_client = PiClient(
        PiClientConfig(base_url="http://pi.local", main_model="qwen4-max"),
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"plan": {"bias": "hold"}})),
    )
    f_client = PiClient(
        PiClientConfig(base_url="http://pi.local", main_model="deepseek-v4.1-flash"),
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"content": "{}"})),
    )
    svc = StrategicReviewService(
        store=store, state_manager=state_mgr, pi_client=s_client, htf_cache=htf
    )
    secret = "k" * 32
    app = FastAPI()
    app.include_router(
        create_pi_internal_router(
            strategic_service=svc, specialist_client=f_client, shared_secret=secret
        )
    )

    run_id = "run_acc_1_GOLDM__H1_1700000000"
    ctx = await svc.resolve_context(
        run_id=run_id, account_id="acc-1", symbol="GOLDM#", timeframe="H1", bar_time=1700000000
    )
    svc._runs[run_id] = ctx

    base_body = {
        "run_id": run_id,
        "account_id": "acc-1",
        "symbol": "GOLDM#",
        "timeframe": "H1",
        "bar_time": 1700000000,
    }
    headers = {"X-Pi-Runtime-Secret": secret}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        # 1) load_skill 加载 3 个按需策略技能
        sk_res = await client.post(
            "/_internal/pi/strategy-tools/load_skill",
            json={**base_body, "input": {"names": ["harmonic-patterns", "smc-structure", "chanlun-wave"]}},
            headers=headers,
        )
        assert sk_res.status_code == 200
        sk_data = sk_res.json()
        assert sk_data["ok"] is True
        assert set(sk_data["skills"].keys()) == {"harmonic-patterns", "smc-structure", "chanlun-wave"}
        assert set(ctx.loaded_skills) == {"harmonic-patterns", "smc-structure", "chanlun-wave"}

        # 2) scan_harmonic_patterns 识别待形成蝙蝠/加特利、分水岭，并动态注册结构槽位
        hm_res = await client.post(
            "/_internal/pi/strategy-tools/scan_harmonic_patterns",
            json={**base_body, "input": {"timeframes": ["H1"]}},
            headers=headers,
        )
        assert hm_res.status_code == 200
        hm_data = hm_res.json()
        assert hm_data["ok"] is True
        h1_hm = hm_data["timeframes"]["H1"]
        assert any(p["type"] == "bat" and p["direction"] == "bearish" for p in h1_hm["forming"])
        assert any(w["watershedPrice"] == 3739.99 for w in h1_hm["watersheds"])
        bat = next(p for p in h1_hm["forming"] if p["type"] == "bat" and p["direction"] == "bearish")
        sl_id = bat["structureIds"]["stopLoss"]
        tp1_id = bat["structureIds"]["target1"]
        tp2_id = bat["structureIds"]["target2"]
        assert sl_id in hm_data["registered_structure_ids"]

        # 3) scan_smc_structure 与 scan_chanlun_wave 均正常返回
        smc_res = await client.post(
            "/_internal/pi/strategy-tools/scan_smc_structure",
            json={**base_body, "input": {"timeframes": ["H4", "H1"]}},
            headers=headers,
        )
        assert smc_res.status_code == 200 and smc_res.json()["ok"] is True

        cw_res = await client.post(
            "/_internal/pi/strategy-tools/scan_chanlun_wave",
            json={**base_body, "input": {"timeframes": ["H4", "H1"]}},
            headers=headers,
        )
        assert cw_res.status_code == 200 and cw_res.json()["ok"] is True
        assert "chanlun" in cw_res.json()["timeframes"]["H1"]
        assert "elliottWave" in cw_res.json()["timeframes"]["H1"]

        # 3b) scan_step_ladder 计算本地筹码分布与双向阶梯并自动注册结构槽位
        sl_res = await client.post(
            "/_internal/pi/strategy-tools/scan_step_ladder",
            json={**base_body, "input": {"swing_timeframe": "H1", "tactical_timeframe": "M15"}},
            headers=headers,
        )
        assert sl_res.status_code == 200
        sl_data = sl_res.json()
        assert sl_data["ok"] is True
        assert sl_data["tacticalVolumeProfile"]["poc"] > 0
        assert sl_data["tacticalVolumeProfile"]["val"] <= sl_data["tacticalVolumeProfile"]["vah"]
        assert sl_data["upwardLadder"]["steps"]
        assert sl_data["downwardLadder"]["steps"]
        assert "H1_TAC_VP_POC" in sl_data["registered_structure_ids"]
        assert "H1_STEP_UP_PREMISE" in sl_data["registered_structure_ids"]

        # 4) 调用上限守卫（scan_harmonic_patterns max_calls_per_run=2）
        hm_res2 = await client.post(
            "/_internal/pi/strategy-tools/scan_harmonic_patterns",
            json={**base_body, "input": {"timeframes": ["H1"]}},
            headers=headers,
        )
        assert hm_res2.json()["ok"] is True
        hm_res3 = await client.post(
            "/_internal/pi/strategy-tools/scan_harmonic_patterns",
            json={**base_body, "input": {"timeframes": ["H1"]}},
            headers=headers,
        )
        assert hm_res3.status_code == 200
        assert hm_res3.json()["ok"] is False
        assert "limit" in hm_res3.json()["error"]

        # 5) 使用刚刚由 scan_harmonic_patterns 动态注册的槽位 ID 提交剧本，必须通过 validator 验真！
        submit_res = await client.post(
            "/_internal/pi/submit-strategy-plan",
            json={
                **base_body,
                "input": {
                    "active_plan_status": "none",
                    "bias": "sell",
                    "confidence": 85,
                    "entry_zone_low": bat["przLow"],
                    "entry_zone_high": bat["przHigh"],
                    "stop_loss": bat["stopLoss"],
                    "take_profit_1": bat["target1"],
                    "take_profit_2": bat["target2"],
                    "invalidation_price": bat["stopLoss"],
                    "allowed_order_types": ["SELL_LIMIT"],
                    "sl_basis": f"{sl_id} @ {bat['stopLoss']}",
                    "tp_basis": f"{tp1_id} @ {bat['target1']} / {tp2_id} @ {bat['target2']}",
                    "summary": "H1 看空蝙蝠 PRZ 埋伏做空",
                    "conditions": "价格触及 3808.71-3810.09 PRZ 收出看空拒绝",
                },
            },
            headers=headers,
        )
        assert submit_res.status_code == 200, submit_res.text
        assert submit_res.json()["passed"] is True

    svc._runs.pop(run_id, None)
    await s_client.close()
    await f_client.close()


async def test_run_review_passes_skills_appendix_and_extra_tools_to_pi_runtime(store: EaStore) -> None:
    bars_h1 = _gold_forming_harmonic_bars()
    for tf in ("D1", "H4", "H1", "M30", "M15"):
        await store.upsert_market_bars("acc-1", "GOLDM#", tf, bars_h1)
    await store.save_tick(
        {"account_id": "acc-1", "symbol": "GOLDM#", "bid": 3730.56, "ask": 3730.89, "spread": 33.0}
    )
    await store.save_heartbeat(
        {"account_id": "acc-1", "balance": 10000.0, "equity": 10000.0, "market_open": True}
    )

    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "plan": {
                    "active_plan_status": "none",
                    "bias": "hold",
                    "confidence": 72,
                    "summary": "等待 3739.99 分水岭表态",
                },
                "terminate": True,
            },
        )

    s_client = PiClient(
        PiClientConfig(base_url="http://pi.local", main_model="qwen4-max"),
        transport=httpx.MockTransport(handler),
    )
    reg = StrategySkillRegistry()
    tool_reg = create_default_strategy_tool_registry(reg)
    svc = StrategicReviewService(
        store=store,
        state_manager=StrategyPlanStateManager(store),
        pi_client=s_client,
        htf_cache=HtfStructureRefreshService(store),
        skill_registry=reg,
        tool_registry=tool_reg,
    )

    res = await svc.run_review("acc-1", "GOLDM#", "H1", str(int(time.time())))
    assert res["status"] == "ok"
    assert len(captured) == 1
    req = captured[0]
    assert "system_prompt_appendix" in req
    assert "战略层分析总框架" in req["system_prompt_appendix"]
    assert "harmonic-patterns" in req["system_prompt_appendix"]
    tool_names = [t["name"] for t in req["extra_tools"]]
    assert tool_names == [
        "load_skill",
        "diagnose_open_positions",
        "preview_plan_validation",
        "scan_harmonic_patterns",
        "scan_step_ladder",
        "scan_smc_structure",
        "scan_divergence_and_fibonacci",
        "scan_price_action_patterns",
        "scan_chanlun_wave",
        "scan_quant_strategy_signals",
    ]

    await s_client.close()


def test_build_market_regime_summary_detects_friday_close_and_atr_expansion() -> None:
    m30_bars = [
        {"open": 3700.0, "high": 3704.0, "low": 3698.0, "close": 3701.0, "atr": 5.0}
        for _ in range(15)
    ]
    # 最后一根 ATR 扩张到 12.5 (> 2.0 * 5.0)
    m30_bars.append({"open": 3701.0, "high": 3720.0, "low": 3695.0, "close": 3715.0, "atr": 12.5})
    regime = build_market_regime_summary(
        symbol="GOLDM#",
        tick={"bid": 3715.0, "ask": 3715.4, "spread": 2.5},
        heartbeat={"market_open": True, "is_trade_allowed": True},
        bars_by_tf={"M30": m30_bars, "H1": m30_bars},
        now_iso="2026-12-11T21:00:00Z",  # 周五 21:00 UTC -> 周五收盘窗口阻断
    )
    assert regime["blocked"] is True
    assert "session.friday_close_window" in regime["blocking_reasons"]
    assert "volatility.atr_expansion" in regime["warnings"]
    assert regime["m30_atr_expansion_ratio"] >= 2.0


async def test_new_five_strategy_tools_and_fib_extension_plan_submission(store: EaStore) -> None:
    """端到端校验新增 5 个策略 Function：价格行为、背离/Fib 扩展、量化引擎、持仓只读诊断、剧本双 R:R 预检。"""
    # 构造一段清晰上涨波段（3600 -> 3750，末端收在 3742 并带锤子线/吞没）
    bars: list[dict[str, Any]] = []
    base_ts = int(time.time()) - 120 * 3600
    for i in range(90):
        mid = 3600.0 + i * 1.6 + ((i % 4) - 1.5) * 3.0
        bars.append(
            {
                "time": base_ts + i * 3600,
                "open": round(mid - 2.0, 2),
                "high": round(mid + 5.0, 2),
                "low": round(mid - 5.0, 2),
                "close": round(mid + 2.0, 2),
                "volume": 1200 - i * 3,
            }
        )
    # 末两根构造标准看涨吞没（前阴后大阳）
    bars[-2] = {
        "time": base_ts + 88 * 3600,
        "open": 3738.0,
        "high": 3739.0,
        "low": 3730.0,
        "close": 3731.0,
        "volume": 900,
    }
    bars[-1] = {
        "time": base_ts + 89 * 3600,
        "open": 3730.0,
        "high": 3750.0,
        "low": 3729.0,
        "close": 3746.0,
        "volume": 1500,
    }

    for tf in ("D1", "H4", "H1", "M30", "M15"):
        await store.upsert_market_bars("acc-2", "GOLDM#", tf, bars)
    await store.save_tick(
        {"account_id": "acc-2", "symbol": "GOLDM#", "bid": 3745.8, "ask": 3746.2, "spread": 2.0}
    )
    # 故意设置巨额账户浮亏（balance=10000, equity=3200）与大额负 profit 持仓，验证持仓诊断不受浮亏误导
    await store.save_heartbeat(
        {
            "account_id": "acc-2",
            "balance": 10000.0,
            "equity": 3200.0,
            "market_open": True,
            "is_trade_allowed": True,
        }
    )
    await store.save_positions(
        {
            "account_id": "acc-2",
            "symbol": "GOLDM#",
            "positions": [
                {
                    "ticket": 9901,
                    "symbol": "GOLDM#",
                    "type": "BUY",
                    "order_class": "market",
                    "lots": 0.10,
                    "open_price": 3710.0,
                    "sl": 3695.0,
                    "tp": 3780.0,
                    "profit": -6800.0,
                    "strategy": "ai_signal",
                    "comment": "gb_ai_signal_A",
                }
            ],
        }
    )

    state_mgr = StrategyPlanStateManager(store)
    htf = HtfStructureRefreshService(store)
    s_client = PiClient(
        PiClientConfig(base_url="http://pi.local", main_model="qwen4-max"),
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"plan": {"bias": "hold"}})),
    )
    f_client = PiClient(
        PiClientConfig(base_url="http://pi.local", main_model="deepseek-v4.1-flash"),
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"content": "{}"})),
    )
    svc = StrategicReviewService(
        store=store, state_manager=state_mgr, pi_client=s_client, htf_cache=htf
    )
    secret = "s" * 32
    app = FastAPI()
    app.include_router(
        create_pi_internal_router(
            strategic_service=svc, specialist_client=f_client, shared_secret=secret
        )
    )

    run_id = "run_acc_2_GOLDM__H1_1700000100"
    ctx = await svc.resolve_context(
        run_id=run_id, account_id="acc-2", symbol="GOLDM#", timeframe="H1", bar_time=1700000100
    )
    svc._runs[run_id] = ctx
    assert "market_regime" in ctx.live_state
    assert ctx.live_state["account"]["equity"] == 10000.0  # 忽略浮亏

    base_body = {
        "run_id": run_id,
        "account_id": "acc-2",
        "symbol": "GOLDM#",
        "timeframe": "H1",
        "bar_time": 1700000100,
    }
    headers = {"X-Pi-Runtime-Secret": secret}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        # 1) scan_price_action_patterns：识别上升通道 + 看涨吞没并注册通道上下轨槽位
        pa_res = await client.post(
            "/_internal/pi/strategy-tools/scan_price_action_patterns",
            json={**base_body, "input": {"timeframes": ["H1"], "lookback": 50}},
            headers=headers,
        )
        assert pa_res.status_code == 200
        pa_data = pa_res.json()
        assert pa_data["ok"] is True
        h1_pa = pa_data["timeframes"]["H1"]
        assert h1_pa["channels"], "应当识别出上升通道"
        assert "H1_CHANNEL_LOWER_1" in pa_data["registered_structure_ids"]
        assert any(
            c["pattern"] == "bullish_engulfing" and c["bias"] == "bullish"
            for c in h1_pa["latestCandlesticks"]
        )

        # 2) scan_divergence_and_fibonacci：注册波段回撤/顺势扩展位、枢轴点与心理整数关口
        df_res = await client.post(
            "/_internal/pi/strategy-tools/scan_divergence_and_fibonacci",
            json={**base_body, "input": {"timeframes": ["H1"], "swing_lookback": 60}},
            headers=headers,
        )
        assert df_res.status_code == 200
        df_data = df_res.json()
        assert df_data["ok"] is True
        fib = df_data["timeframes"]["H1"]["fibonacci"]
        assert fib["impulseDirection"] == "bullish"
        assert fib["extensions"]["1272"] > fib["swingHigh"]
        assert fib["extensions"]["1618"] > fib["extensions"]["1272"]
        assert "H1_FIB_RET_618" in df_data["registered_structure_ids"]
        assert "H1_FIB_EXT_1272" in df_data["registered_structure_ids"]
        assert "H1_FIB_EXT_1618" in df_data["registered_structure_ids"]
        assert "H1_PIVOT_P" in df_data["registered_structure_ids"]
        assert df_data["psychologicalLevels"]

        # 3) scan_quant_strategy_signals：只读执行量化多子策略引擎
        qt_res = await client.post(
            "/_internal/pi/strategy-tools/scan_quant_strategy_signals",
            json={**base_body, "input": {"include_logs": True}},
            headers=headers,
        )
        assert qt_res.status_code == 200
        qt_data = qt_res.json()
        assert qt_data["ok"] is True
        assert qt_data["canProduceLiveCommands"] is False
        assert qt_data["decision"] in ("signal", "no_signal")

        # 4) diagnose_open_positions：只读技术诊断，不产生 adverse_group_exit 浮亏平仓建议
        pos_res = await client.post(
            "/_internal/pi/strategy-tools/diagnose_open_positions",
            json={**base_body, "input": {}},
            headers=headers,
        )
        assert pos_res.status_code == 200
        pos_data = pos_res.json()
        assert pos_data["ok"] is True
        assert pos_data["hasAiExposure"] is True
        assert pos_data["canProduceLiveCommands"] is False
        assert pos_data["openAiPositions"][0]["ticket"] == 9901
        assert pos_data["openAiPositions"][0]["priceMoveInH1Atr"] > 0
        assert not any(
            "adverse_group_exit" in str(a.get("reason", ""))
            for a in pos_data["technicalAdvisories"]
        )

        # 5) preview_plan_validation + submit-strategy-plan：使用 H1_FIB_EXT_1272/1618 构建破新高顺势剧本
        ret_618 = fib["retracements"]["618"]
        ret_500 = fib["retracements"]["500"]
        sl_price = round(fib["swingLow"] - 2.0, 2)
        tp1_price = fib["extensions"]["1272"]
        tp2_price = fib["extensions"]["1618"]
        candidate_plan = {
            "bias": "buy",
            "entry_zone_low": round(ret_618, 2),
            "entry_zone_high": round(ret_500, 2),
            "stop_loss": sl_price,
            "take_profit_1": tp1_price,
            "take_profit_2": tp2_price,
            "invalidation_price": round(ret_618, 2),
            "sl_basis": f"H1_FIB_RET_786 外侧波段起点防守 @ {sl_price}",
            "tp_basis": f"H1_FIB_EXT_1272 @ {tp1_price} / H1_FIB_EXT_1618 @ {tp2_price}",
        }
        prev_res = await client.post(
            "/_internal/pi/strategy-tools/preview_plan_validation",
            json={**base_body, "input": candidate_plan},
            headers=headers,
        )
        assert prev_res.status_code == 200
        prev_data = prev_res.json()
        assert prev_data["ok"] is True
        assert prev_data["wouldPass"] is True, prev_data
        assert prev_data["rrMetrics"]["worstEdgeRr"]["tp1"] >= 1.0
        assert prev_data["rrMetrics"]["worstEdgeRr"]["tp2"] >= 1.5
        assert "maxValidEntryZoneHigh" in prev_data["rrMetrics"]
        assert "totalScore" in prev_data["evidenceSupport"]

        sub_res = await client.post(
            "/_internal/pi/submit-strategy-plan",
            json={
                **base_body,
                "input": {
                    **candidate_plan,
                    "active_plan_status": "none",
                    "confidence": 82,
                    "allowed_order_types": ["BUY_LIMIT"],
                    "summary": "回踩 0.5-0.618 黄金分割接多，目标看向 1.272/1.618 顺势扩展位",
                    "conditions": "回踩企稳收阳",
                },
            },
            headers=headers,
        )
        assert sub_res.status_code == 200
        assert sub_res.json()["passed"] is True

    svc._runs.pop(run_id, None)
    await s_client.close()
    await f_client.close()


async def test_adhoc_resolve_context_persists_dynamic_structures_across_callbacks(
    store: EaStore,
) -> None:
    """未走 run_review 的临时复盘 run_id 跨多次内网回调时，必须保留动态注册的结构槽位与调用计数。"""
    bars_h1 = _gold_forming_harmonic_bars()
    for tf in ("D1", "H4", "H1", "M30", "M15"):
        await store.upsert_market_bars("acc-adhoc", "GOLDM#", tf, bars_h1)
    await store.save_tick(
        {
            "account_id": "acc-adhoc",
            "symbol": "GOLDM#",
            "bid": 3730.56,
            "ask": 3730.89,
            "spread": 33.0,
            "time": "23:57:50",
        }
    )

    s_client = PiClient(
        PiClientConfig(base_url="http://pi.local", main_model="qwen4-max"),
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"plan": {"bias": "hold"}})),
    )
    svc = StrategicReviewService(
        store=store,
        state_manager=StrategyPlanStateManager(store),
        pi_client=s_client,
        htf_cache=HtfStructureRefreshService(store),
    )
    adhoc_id = "adhoc_verify_run_1"
    ctx1 = await svc.resolve_context(
        run_id=adhoc_id, account_id="acc-adhoc", symbol="GOLDM#", timeframe="H1"
    )
    out = await svc.execute_strategy_tool(ctx1, "scan_divergence_and_fibonacci", {"timeframes": ["H1"]})
    assert out["ok"] is True
    assert "H1_FIB_EXT_1272" in out["registered_structure_ids"]

    # 第二次不预置 _runs 直接 resolve_context，必须命中同一缓存实例
    ctx2 = await svc.resolve_context(
        run_id=adhoc_id, account_id="acc-adhoc", symbol="GOLDM#", timeframe="H1"
    )
    assert ctx2 is ctx1
    assert any(c["id"] == "H1_FIB_EXT_1272" for c in ctx2.candidate_structures)
    await s_client.close()


def test_volume_profile_and_step_ladder_on_two_cluster_ea_bars() -> None:
    """验证基于 EA 本地 Tick Volume 的双筹码峰（HVN）、断崖真空带（LVN）与双向三级闯关阶梯构建。"""
    bars: list[dict[str, Any]] = []
    ts = 1796600000
    # 上方筹码密集峰 3754 ~ 3790（大体量 4000），冲高诱多 3832
    for i in range(40):
        mid = 3772.0 + (i % 7 - 3) * 4.0
        bars.append(
            {
                "time": ts + i * 900,
                "open": mid - 2.0,
                "high": mid + 4.0,
                "low": mid - 4.0,
                "close": mid + 2.0,
                "volume": 4000,
            }
        )
    bars.append({"time": ts + 40 * 900, "open": 3780.0, "high": 3832.0, "low": 3775.0, "close": 3785.0, "volume": 600})
    # 快速单边跌穿真空带 3732 ~ 3752（极低成交量 250）至 3641.5
    for j, price in enumerate((3745.0, 3710.0, 3670.0, 3645.0), start=41):
        bars.append(
            {
                "time": ts + j * 900,
                "open": price + 8.0,
                "high": price + 10.0,
                "low": price - 3.5,
                "close": price,
                "volume": 250,
            }
        )
    # 1浪拉升至 3740 -> 2浪回踩 3685 -> 下方筹码密集峰 3718 ~ 3730（大体量 3200）
    bars.append({"time": ts + 46 * 900, "open": 3650.0, "high": 3740.0, "low": 3648.0, "close": 3737.0, "volume": 900})
    bars.append({"time": ts + 47 * 900, "open": 3736.0, "high": 3737.0, "low": 3685.0, "close": 3692.0, "volume": 800})
    for k in range(25):
        mid = 3724.0 + (k % 5 - 2) * 2.0
        bars.append(
            {
                "time": ts + (48 + k) * 900,
                "open": mid - 1.5,
                "high": mid + 2.5,
                "low": mid - 2.5,
                "close": mid + 1.5,
                "volume": 3200,
            }
        )

    vp = compute_volume_profile(bars)
    assert 3750.0 <= vp["poc"] <= 3792.0
    assert vp["val"] < vp["poc"] < vp["vah"]
    assert len(vp["hvns"]) >= 2, f"应识别上下两个筹码密集峰, got={vp['hvns']}"
    assert len(vp["lvns"]) >= 1, f"应识别中间低成交量真空带, got={vp['lvns']}"

    ladder = build_step_ladder(swing_bars=bars, tactical_bars=bars, current_price=3730.5, timeframe_label="H1")
    assert ladder["ok"] is True
    up = ladder["upwardLadder"]
    assert up["premiseFloor"] <= 3730.5
    assert len(up["steps"]) >= 2
    assert up["steps"][0]["gatePrice"] <= up["steps"][0]["zoneHigh"]
    assert up["fullTargetZone"]["zoneHigh"] > 3754.0
    struct_ids = {s["id"] for s in ladder["structures"]}
    assert {"H1_TAC_VP_POC", "H1_STEP_UP_PREMISE", "H1_STEP_UP_GATE_1", "H1_STEP_UP_Z1_HIGH"} <= struct_ids
