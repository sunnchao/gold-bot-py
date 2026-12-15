"""双层 AI 交易 Agent 全生命周期端到端测试（Phase 1 + Phase 2 + Phase 3 Full-Lifecycle E2E）。

通过真实 `create_api_app` + `create_dual_layer_runtime` + SQLite 完整迁移库（含 0020）+ 仿真 EA HTTP 链路，
端到端验证：
1. Phase 1：同周期剔除 1s 新芽线（保留最新完整 1 小时数据）+ D1/H4 已收盘基准 Pivot 不漂移 + 日内实时极值槽位 +
   点差微点/价格双单位无幻觉 + Specialist 禁冗余 thinking 与字段完整 + 多品种整点并发信号量限流；
2. Phase 2：阶梯闯关门禁解锁 → 60/40 拆单成交对账 → A 腿 TP1 平仓（MT5 dealTicket + position_id）回链 plan_id →
   B 腿自动下发 MODIFY 推保本 + 并发平仓记忆幂等防双写 + 8 次整点复盘不冲刷平仓记忆 + Skill 胜率自校准 +
   破 invalidation_price 自动撤挂单并平在途单 + 战略多空反转自动平旧反向单；
3. Phase 3：高危宏观数据黑窗拦截与解除、跨品种 SMT 背离与总敞口感知、qwen4-max 思维链与 Token 留痕落库、
   5 位小数外汇 `EURUSDm#` 精确归因、`/api/v1/agent/*` 多品种驾驶舱与人工协同控制、EA 下载/版本端点可用。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from backend.agents.tools.pi_client import PiClient, PiClientConfig
from backend.api.app import create_api_app
from backend.persistence.store import EaStore, create_sqlite_store
from backend.services.strategy.runtime import create_dual_layer_runtime

ADMIN_TOKEN = "e2e_admin_secret_token_32chars_ok"
PI_SECRET = "e2e_pi_shared_secret_32chars_ok!!"
ACCOUNT_ID = "81124211"
AUTH_HEADERS = {"X-API-Token": ADMIN_TOKEN}


def _generate_ohlcv_series(
    start_ts: int,
    step_sec: int,
    count: int,
    base_price: float,
    amplitude: float,
) -> list[dict[str, Any]]:
    bars: list[dict[str, Any]] = []
    for i in range(count):
        wave = ((i % 9) - 4) * (amplitude * 0.25)
        o = round(base_price + wave, 5)
        h = round(o + amplitude * 0.6, 5)
        low = round(o - amplitude * 0.5, 5)
        c = round(o + amplitude * 0.15, 5)
        bars.append(
            {
                "time": start_ts + i * step_sec,
                "open": o,
                "high": h,
                "low": low,
                "close": c,
                "volume": 150 + (i % 40) * 5,
            }
        )
    return bars


async def _wait_until(predicate: Any, timeout: float = 5.0) -> None:
    """轮询等待后台异步任务落库完成，消除全量测试高负载下的固定 sleep 竞态。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        outcome = predicate()
        if asyncio.iscoroutine(outcome):
            outcome = await outcome
        if outcome:
            return
        if loop.time() >= deadline:
            raise AssertionError("timed out waiting for async condition")
        await asyncio.sleep(0.015)


async def _has_len_at_least(coro: Any, minimum: int) -> bool:
    items = await coro
    return len(items) >= minimum


async def _has_command(store: EaStore, account_id: str, action: str, ticket: int | None = None) -> bool:
    cmds = await store.list_commands(account_id)
    for c in cmds:
        if str(c.get("status", "")).lower() != "queued":
            continue
        if str(c.get("action", "")).upper() != action.upper():
            continue
        if ticket is not None and int(c.get("ticket") or 0) != ticket:
            continue
        return True
    return False


async def _active_plan_changed(store: EaStore, account_id: str, symbol: str, old_plan_id: str) -> bool:
    current = await store.get_active_plan(account_id, symbol)
    return current is not None and str(current.get("plan_id")) != old_plan_id


@pytest.mark.asyncio
async def test_e2e_phase1_anchor_stability_spread_units_specialists_and_concurrency(
    tmp_path: Path,
) -> None:
    """验证 Phase 1 全部核心止血能力 + Phase 3 跨品种/宏观感知与思维链落库。"""
    store: EaStore = create_sqlite_store(str(tmp_path / "e2e_phase1.db"))
    app_holder: dict[str, Any] = {}
    captured_fast_bodies: list[dict[str, Any]] = []
    captured_market_contexts: list[dict[str, Any]] = []
    captured_live_states: list[dict[str, Any]] = []
    in_flight = 0
    peak_in_flight = 0

    async def strategic_handler(request: httpx.Request) -> httpx.Response:
        nonlocal in_flight, peak_in_flight
        assert request.url.path == "/v1/agent/strategic"
        req_body = json.loads(request.content.decode("utf-8"))
        assert req_body.get("include_trace") is True

        in_flight += 1
        peak_in_flight = max(peak_in_flight, in_flight)
        try:
            await asyncio.sleep(0.03)
            scope = {
                "account_id": req_body["account_id"],
                "symbol": req_body["symbol"],
                "timeframe": req_body["timeframe"],
                "bar_time": req_body["bar_time"],
                "run_id": req_body["run_id"],
            }
            cb_headers = {"x-pi-runtime-secret": PI_SECRET}
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app_holder["app"]),
                base_url="http://backend.internal",
            ) as cb:
                mc_res = await cb.post("/_internal/pi/market-context", json=scope, headers=cb_headers)
                assert mc_res.status_code == 200
                mc = mc_res.json()
                captured_market_contexts.append(mc)

                ls_res = await cb.post("/_internal/pi/live-state", json=scope, headers=cb_headers)
                assert ls_res.status_code == 200
                captured_live_states.append(ls_res.json())

                risk_res = await cb.post("/_internal/pi/specialists/risk", json=scope, headers=cb_headers)
                assert risk_res.status_code == 200
                risk_data = risk_res.json()
                assert risk_data.get("advisory_only") is True
                assert "suggestedSL" not in risk_data

                sk_res = await cb.post(
                    "/_internal/pi/strategy-tools/load_skill",
                    json={**scope, "input": {"names": ["step-ladder"]}},
                    headers=cb_headers,
                )
                assert sk_res.status_code == 200

                sub_res = await cb.post(
                    "/_internal/pi/submit-strategy-plan",
                    json={
                        **scope,
                        "input": {
                            "active_plan_status": "none",
                            "bias": "hold",
                            "confidence": 65,
                            "summary": f"{req_body['symbol']} 结构等待回踩确认",
                        },
                    },
                    headers=cb_headers,
                )
                assert sub_res.status_code == 200
                approved = sub_res.json()["plan"]

            return httpx.Response(
                200,
                json={
                    "plan": approved,
                    "terminate": True,
                    "trace": {
                        "turns": 2,
                        "reasoning": f"已核验 {req_body['symbol']} 已收盘 Pivot 锚稳定且点差成本正常。",
                        "toolCalls": [
                            {"tool": "get_market_structure", "durationMs": 8, "ok": True},
                            {"tool": "run_risk_specialist", "durationMs": 15, "ok": True},
                        ],
                    },
                    "usage": {"inputTokens": 3100, "outputTokens": 620, "totalTokens": 3720},
                    "timing": {"durationMs": 42},
                },
            )
        finally:
            in_flight -= 1

    def fast_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_fast_bodies.append(body)
        payload_text = json.dumps(
            {
                "riskLevel": "low",
                "maxPositionSize": 0.1,
                "suggestedSL": 3690.0,
                "suggestedTP": 3780.0,
                "warnings": ["点差正常 (Spread normal)"],
                "addOn": False,
            }
        )
        sse = (
            f'event: done\ndata: {json.dumps({"content": payload_text, "stopReason": "stop"})}\n\n'
        )
        return httpx.Response(200, content=sse.encode("utf-8"), headers={"content-type": "text/event-stream"})

    strategic_pi = PiClient(
        PiClientConfig(base_url="http://pi.local", main_model="qwen4-max"),
        transport=httpx.MockTransport(strategic_handler),
    )
    fast_pi = PiClient(
        PiClientConfig(base_url="http://pi.local", main_model="deepseek-v4.1-flash", thinking_disabled=True),
        transport=httpx.MockTransport(fast_handler),
    )

    dual_rt = create_dual_layer_runtime(
        store=store,
        env={"PI_RUNTIME_SHARED_SECRET": PI_SECRET, "GB_STRATEGIC_MAX_CONCURRENCY": "2"},
        strategic_pi_client=strategic_pi,
        fast_pi_client=fast_pi,
    )
    # 显式限制战略并发度为 2，用于验证 4 品种整点并发队列不超限
    dual_rt.strategic_service._review_semaphore = asyncio.Semaphore(2)

    app = create_api_app(
        {
            "store": store,
            "ai_architecture_mode": "dual_layer",
            "bar_close_events": dual_rt.router,
            "internal_router": dual_rt.internal_router,
            "on_positions_saved": dual_rt.on_positions_saved,
            "on_trades_saved": dual_rt.on_trades_saved,
            "valid_tokens": {ADMIN_TOKEN},
            "token_accounts": {ADMIN_TOKEN: set()},
            "admin_tokens": {ADMIN_TOKEN},
        }
    )
    dual_rt.bind_app(app)
    app_holder["app"] = app

    # 设定基准日 UTC 2026-12-11 00:00:00 = 1796947200
    day0 = 1796947200
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        await client.post(
            "/register",
            json={
                "account_id": ACCOUNT_ID,
                "broker": "XMGlobal",
                "server_name": "XMGlobal-MT5",
                "currency": "USD",
                "leverage": 500,
                "strategic_timeframe": "H1",
                "patrol_timeframe": "M15",
            },
            headers=AUTH_HEADERS,
        )
        await client.post(
            "/heartbeat",
            json={
                "account_id": ACCOUNT_ID,
                "balance": 10000.0,
                "equity": 10000.0,
                "free_margin": 9800.0,
                "market_open": True,
                "is_trade_allowed": True,
                "server_time": "2026.12.11 17:00",
            },
            headers=AUTH_HEADERS,
        )
        # GOLDM# 推送 30 points 点差（真实价差 $0.30），SILVERM# 推送逆向走势触发贵金属 SMT 背离
        await client.post(
            "/tick",
            json={"account_id": ACCOUNT_ID, "symbol": "GOLDM#", "bid": 3720.00, "ask": 3720.30, "spread": 30},
            headers=AUTH_HEADERS,
        )
        await client.post(
            "/tick",
            json={"account_id": ACCOUNT_ID, "symbol": "SILVERM#", "bid": 30.200, "ask": 30.220, "spread": 20},
            headers=AUTH_HEADERS,
        )

        # 构造 SILVERM# 过去 30 根 H1 下跌走势，用于验证跨品种 SMT 背离检测
        silver_h1 = _generate_ohlcv_series(day0 - 15 * 3600, 3600, 32, 31.20, 0.15)
        for idx, b in enumerate(silver_h1):
            b["close"] = round(31.50 - idx * 0.04, 3)
        await client.post(
            "/bars",
            json={
                "account_id": ACCOUNT_ID,
                "symbol": "SILVERM#",
                "timeframe": "H1",
                "bar_close_event": False,
                "bars": silver_h1,
            },
            headers=AUTH_HEADERS,
        )

        # 构造 GOLDM# D1：昨日已完整收盘 D1 (day0 - 86400) + 今日未收盘形成中 D1 (day0, high=3766.88)
        d1_bars = _generate_ohlcv_series(day0 - 35 * 86400, 86400, 35, 3690.0, 45.0)
        d1_bars[-1] = {
            "time": day0 - 86400,  # 昨日已收盘 D1（固定基准）
            "open": 3690.0,
            "high": 3740.0,
            "low": 3670.0,
            "close": 3720.0,
            "volume": 12000,
        }
        d1_forming_17h = {
            "time": day0,  # 今日盘中未收盘 D1
            "open": 3720.0,
            "high": 3766.88,
            "low": 3705.10,
            "close": 3720.15,
            "volume": 8500,
        }
        await client.post(
            "/bars",
            json={
                "account_id": ACCOUNT_ID,
                "symbol": "GOLDM#",
                "timeframe": "D1",
                "bar_close_event": False,
                "bars": [*d1_bars, d1_forming_17h],
            },
            headers=AUTH_HEADERS,
        )

        # 构造 GOLDM# H4：上一根完整 H4 (12:00~16:00, 振幅 $32) + 16:00 刚走 1 小时残缺 H4 (振幅仅 $1.46！)
        h4_bars = _generate_ohlcv_series(day0 + 16 * 3600 - 35 * 14400, 14400, 35, 3705.0, 28.0)
        h4_bars[-1] = {
            "time": day0 + 12 * 3600,  # 12:00~16:00 已收盘完整 H4
            "open": 3702.0,
            "high": 3732.0,
            "low": 3700.0,
            "close": 3720.0,
            "volume": 4200,
        }
        h4_forming_17h = {
            "time": day0 + 16 * 3600,  # 16:00~20:00 盘中未收盘 H4（模拟线上振幅仅 1.46 病灶）
            "open": 3720.0,
            "high": 3721.00,
            "low": 3719.54,
            "close": 3720.15,
            "volume": 410,
        }
        await client.post(
            "/bars",
            json={
                "account_id": ACCOUNT_ID,
                "symbol": "GOLDM#",
                "timeframe": "H4",
                "bar_close_event": False,
                "bars": [*h4_bars, h4_forming_17h],
            },
            headers=AUTH_HEADERS,
        )

        # 构造 GOLDM# H1 在 17:00:01 收盘触发：[-2] 为 16:00~17:00 完整一小时数据（涨势），[-1] 为 17:00:00 1秒新芽线
        h1_bars = _generate_ohlcv_series(day0 + 16 * 3600 - 44 * 3600, 3600, 45, 3690.0, 18.0)
        for idx, b in enumerate(h1_bars):
            b["close"] = round(3680.0 + idx * 0.95, 2)
        h1_bars[-1] = {
            "time": day0 + 16 * 3600,  # 16:00~17:00 刚走完的最近一小时完整 K 线！
            "open": 3712.0,
            "high": 3728.5,
            "low": 3710.0,
            "close": 3724.8,
            "volume": 1850,
        }
        h1_newborn_17h = {
            "time": day0 + 17 * 3600,  # 17:00:01 刚跳出 1 秒的新芽 K 线（shift=0）
            "open": 3724.8,
            "high": 3724.85,
            "low": 3724.79,
            "close": 3724.81,
            "volume": 2,
        }

        res_17h = await client.post(
            "/bars",
            json={
                "account_id": ACCOUNT_ID,
                "symbol": "GOLDM#",
                "timeframe": "H1",
                "bar_close_event": True,
                "closed_bar_time": day0 + 16 * 3600,
                "bars": [*h1_bars, h1_newborn_17h],
            },
            headers=AUTH_HEADERS,
        )
        assert res_17h.status_code == 200
        await _wait_until(lambda: store.list_strategic_run_traces(ACCOUNT_ID, "GOLDM#"))

        assert len(captured_market_contexts) == 1
        mc_17h = captured_market_contexts[0]
        ls_17h = captured_live_states[0]

        # 1) 验证 H1 最新指标取的是 16:00~17:00 完整收盘 K 线 (close=3724.8, high=3728.5)，而非 17:00 1秒芽线
        assert mc_17h["indicators"]["H1"]["close"] == 3724.8
        assert mc_17h["indicators"]["H1"]["high"] == 3728.5
        assert mc_17h["indicators"]["H1"]["pp"] is not None
        assert mc_17h["indicators"]["H1"]["fib_618"] is not None

        # 2) 验证 D1 / H4 Pivot 严格锁定上一根完整收盘 K 线，同时保留今日实时极值 D1_INTRADAY_HIGH=3766.88
        cands_17h = {c["id"]: c["price"] for c in mc_17h["candidate_structures"]}
        expected_d1_pp = round((3740.0 + 3670.0 + 3720.0) / 3.0, 2)  # 3710.0
        expected_h4_pp = round((3732.0 + 3700.0 + 3720.0) / 3.0, 2)  # 3717.33
        assert cands_17h["D1_PIVOT_PP"] == expected_d1_pp
        assert cands_17h["H4_PIVOT_PP"] == expected_h4_pp
        assert cands_17h["D1_INTRADAY_HIGH"] == 3766.88

        # 3) 模拟 1 小时后 (18:00:01) 当日 D1/H4 盘中继续大幅波动，验证 D1_PIVOT_PP 与 H4_PIVOT_PP 零漂移！
        d1_forming_18h = {**d1_forming_17h, "high": 3782.40, "close": 3775.00}
        h4_forming_18h = {**h4_forming_17h, "high": 3782.40, "close": 3775.00}
        await client.post(
            "/bars",
            json={
                "account_id": ACCOUNT_ID,
                "symbol": "GOLDM#",
                "timeframe": "D1",
                "bar_close_event": False,
                "bars": [*d1_bars, d1_forming_18h],
            },
            headers=AUTH_HEADERS,
        )
        await client.post(
            "/bars",
            json={
                "account_id": ACCOUNT_ID,
                "symbol": "GOLDM#",
                "timeframe": "H4",
                "bar_close_event": False,
                "bars": [*h4_bars, h4_forming_18h],
            },
            headers=AUTH_HEADERS,
        )
        h1_17_closed = {
            "time": day0 + 17 * 3600,
            "open": 3724.8,
            "high": 3782.40,
            "low": 3724.0,
            "close": 3775.0,
            "volume": 2400,
        }
        h1_18_newborn = {
            "time": day0 + 18 * 3600,
            "open": 3775.0,
            "high": 3775.1,
            "low": 3774.9,
            "close": 3775.05,
            "volume": 1,
        }
        await client.post(
            "/bars",
            json={
                "account_id": ACCOUNT_ID,
                "symbol": "GOLDM#",
                "timeframe": "H1",
                "bar_close_event": True,
                "closed_bar_time": day0 + 17 * 3600,
                "bars": [*h1_bars, h1_17_closed, h1_18_newborn],
            },
            headers=AUTH_HEADERS,
        )
        await _wait_until(
            lambda: _has_len_at_least(store.list_strategic_run_traces(ACCOUNT_ID, "GOLDM#"), 2)
        )
        assert len(captured_market_contexts) == 2
        cands_18h = {c["id"]: c["price"] for c in captured_market_contexts[1]["candidate_structures"]}
        assert cands_18h["D1_PIVOT_PP"] == expected_d1_pp, "日内未收盘 D1 不得引发 D1_PIVOT 漂移"
        assert cands_18h["H4_PIVOT_PP"] == expected_h4_pp, "4h 内未收盘 H4 不得引发 H4_PIVOT 漂移"
        assert cands_18h["D1_INTRADAY_HIGH"] == 3782.40, "最新一小时创出的日内新高必须实时感知"

        # 4) 验证双单位点差、Specialist thinking=disabled、跨品种 SMT 背离与思维链落库
        assert ls_17h["tick"]["spread_points"] == 30.0
        assert ls_17h["tick"]["spread_price"] == 0.3
        assert ls_17h["tick"]["spread_unit"] == "points"
        assert ls_17h["tick"]["spread_atr_pct"] is not None and ls_17h["tick"]["spread_atr_pct"] < 10.0
        assert any("SMT 背离" in note for note in ls_17h["cross_asset_context"]["confluence_notes"])
        assert ls_17h["economic_events"]["blackout_active"] is False
        assert captured_fast_bodies and captured_fast_bodies[0].get("thinking") == {"type": "disabled"}

        traces = await store.list_strategic_run_traces(ACCOUNT_ID, "GOLDM#")
        assert len(traces) >= 2
        assert "已收盘 Pivot 锚稳定" in traces[0]["reasoning"]
        assert traces[0]["usage"]["totalTokens"] == 3720
        assert "step-ladder" in traces[0]["skills_used"]

        # 5) 验证整点 4 品种并发信号量限流（semaphore=2，峰值并发绝不超过 2 且全部成功）
        extra_specs = (
            ("EURUSDM#", 1.0850, 0.0020),
            ("GBPUSDM#", 1.2750, 0.0025),
            ("US100CASH#", 21500.0, 80.0),
        )
        for extra_sym, base_p, amp in extra_specs:
            series = _generate_ohlcv_series(day0 - 40 * 3600, 3600, 40, base_p, amp)
            await store.upsert_market_bars(ACCOUNT_ID, extra_sym, "H1", series)

        peak_in_flight = 0
        results = await asyncio.gather(
            dual_rt.strategic_service.run_review(ACCOUNT_ID, "GOLDM#", "H1", str(day0 + 19 * 3600)),
            dual_rt.strategic_service.run_review(ACCOUNT_ID, "EURUSDM#", "H1", str(day0 + 19 * 3600)),
            dual_rt.strategic_service.run_review(ACCOUNT_ID, "GBPUSDM#", "H1", str(day0 + 19 * 3600)),
            dual_rt.strategic_service.run_review(ACCOUNT_ID, "US100CASH#", "H1", str(day0 + 19 * 3600)),
        )
        assert all(r["status"] == "ok" for r in results)
        assert peak_in_flight <= 2, f"整点并发度 {peak_in_flight} 超出信号量上限 2"

    await dual_rt.shutdown()
    await store.close()


@pytest.mark.asyncio
async def test_e2e_phase2_and_phase3_full_position_lifecycle_memory_blackout_and_cockpit(
    tmp_path: Path,
) -> None:
    """验证开仓闯关 → 60/40 拆单 → A腿TP1止盈推B腿保本 → 因果记忆与Skill统计 → 破失效位/反手自动平仓 → 黑窗与驾驶舱。"""
    store: EaStore = create_sqlite_store(str(tmp_path / "e2e_full_lifecycle.db"))
    app_holder: dict[str, Any] = {}
    next_strategic_proposal: dict[str, Any] = {}
    patrol_ai_decisions: list[dict[str, Any]] = [{"action": "MARKET_ORDER", "direction": "BUY"}]

    async def strategic_handler(request: httpx.Request) -> httpx.Response:
        req_body = json.loads(request.content.decode("utf-8"))
        scope = {
            "account_id": req_body["account_id"],
            "symbol": req_body["symbol"],
            "timeframe": req_body["timeframe"],
            "bar_time": req_body["bar_time"],
            "run_id": req_body["run_id"],
        }
        cb_headers = {"x-pi-runtime-secret": PI_SECRET}
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app_holder["app"]),
            base_url="http://backend.internal",
        ) as cb:
            mc = (await cb.post("/_internal/pi/market-context", json=scope, headers=cb_headers)).json()
            await cb.post(
                "/_internal/pi/strategy-tools/load_skill",
                json={**scope, "input": {"names": ["step-ladder"]}},
                headers=cb_headers,
            )
            by_price: dict[float, dict[str, Any]] = {}
            for item in mc["candidate_structures"]:
                p_val = round(float(item["price"]), 5)
                if p_val > 0 and p_val not in by_price:
                    by_price[p_val] = item
            cands = [by_price[k] for k in sorted(by_price.keys())]
            proposal = dict(next_strategic_proposal)
            if not proposal:
                # 从去重价格后的真实候选结构槽位构造合法 BUY 剧本（gate_p 高于初始 tick=3695）
                low_anchor = cands[0]
                tp1_anchor = cands[-2]
                tp2_anchor = cands[-1]
                mid_low = round(float(low_anchor["price"]) + 8.0, 2)
                mid_high = round(mid_low + 4.0, 2)
                gate_p = round(max(mid_high + 6.0, 3708.0), 2)
                proposal = {
                    "active_plan_status": "none",
                    "bias": "buy",
                    "confidence": 85,
                    "summary": "阶梯闯关多头剧本",
                    "entry_zone_low": mid_low,
                    "entry_zone_high": mid_high,
                    "stop_loss": round(float(low_anchor["price"]) - 1.5, 2),
                    "take_profit_1": float(tp1_anchor["price"]),
                    "take_profit_2": float(tp2_anchor["price"]),
                    "invalidation_price": float(low_anchor["price"]),
                    "allowed_order_types": ["MARKET", "BUY_LIMIT"],
                    "sl_basis": f"{low_anchor['id']} @ {low_anchor['price']}",
                    "tp_basis": (
                        f"{tp1_anchor['id']} @ {tp1_anchor['price']} / "
                        f"{tp2_anchor['id']} @ {tp2_anchor['price']}"
                    ),
                    "conditions": "触达门禁后回踩入场区做多",
                    "gate_trigger_price": gate_p,
                    "gate_trigger_mode": "touch",
                }
            sub_res = await cb.post(
                "/_internal/pi/submit-strategy-plan",
                json={**scope, "input": proposal},
                headers=cb_headers,
            )
            assert sub_res.status_code == 200, f"plan validation failed: {sub_res.text}"
            approved = sub_res.json()["plan"]

        return httpx.Response(
            200,
            json={
                "plan": approved,
                "terminate": True,
                "trace": {"turns": 2, "reasoning": "阶梯支撑清晰", "toolCalls": []},
                "usage": {"inputTokens": 2000, "outputTokens": 400, "totalTokens": 2400},
                "timing": {"durationMs": 30},
            },
        )

    def fast_handler(_request: httpx.Request) -> httpx.Response:
        decision = patrol_ai_decisions.pop(0) if patrol_ai_decisions else {"action": "HOLD"}
        sse = (
            "event: done\ndata: "
            + json.dumps(
                {
                    "content": "",
                    "stopReason": "toolUse",
                    "toolUse": {"id": "call_p1", "name": "patrol_decision", "input": decision},
                }
            )
            + "\n\n"
        )
        return httpx.Response(200, content=sse.encode("utf-8"), headers={"content-type": "text/event-stream"})

    strategic_pi = PiClient(
        PiClientConfig(base_url="http://pi.local", main_model="qwen4-max"),
        transport=httpx.MockTransport(strategic_handler),
    )
    fast_pi = PiClient(
        PiClientConfig(base_url="http://pi.local", main_model="deepseek-v4.1-flash", thinking_disabled=True),
        transport=httpx.MockTransport(fast_handler),
    )
    dual_rt = create_dual_layer_runtime(
        store=store,
        env={"PI_RUNTIME_SHARED_SECRET": PI_SECRET},
        strategic_pi_client=strategic_pi,
        fast_pi_client=fast_pi,
    )
    app = create_api_app(
        {
            "store": store,
            "ai_architecture_mode": "dual_layer",
            "bar_close_events": dual_rt.router,
            "internal_router": dual_rt.internal_router,
            "on_positions_saved": dual_rt.on_positions_saved,
            "on_trades_saved": dual_rt.on_trades_saved,
            "valid_tokens": {ADMIN_TOKEN},
            "token_accounts": {ADMIN_TOKEN: set()},
            "admin_tokens": {ADMIN_TOKEN},
        }
    )
    dual_rt.bind_app(app)
    app_holder["app"] = app

    t0 = 1797000000
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        # 0) 验证 EA 版本与源码下载端点正常返回包含 position_id 的最新脚本
        ver_res = await client.get("/version_check?platform=mt5", headers=AUTH_HEADERS)
        assert ver_res.status_code == 200
        dl_res = await client.get("/api/ea/download?platform=mt5", headers=AUTH_HEADERS)
        assert dl_res.status_code == 200
        assert b"position_id" in dl_res.content

        await client.post(
            "/register",
            json={
                "account_id": ACCOUNT_ID,
                "broker": "XM",
                "server_name": "XM-Real",
                "currency": "USD",
                "leverage": 500,
                "strategic_timeframe": "H1",
                "patrol_timeframe": "M15",
            },
            headers=AUTH_HEADERS,
        )
        await client.post(
            "/heartbeat",
            json={
                "account_id": ACCOUNT_ID,
                "balance": 15000.0,
                "equity": 15000.0,
                "free_margin": 15000.0,
                "market_open": True,
                "is_trade_allowed": True,
                "server_time": "2026.12.12 10:00",
            },
            headers=AUTH_HEADERS,
        )

        # 注入宽跨度 H1 K 线（3680 ~ 3840），生成充足的波段候选槽位供 validator 严格校验通过
        h1_bars = _generate_ohlcv_series(t0 - 50 * 3600, 3600, 50, 3750.0, 55.0)
        h1_bars[-3]["low"] = 3686.0
        h1_bars[-5]["high"] = 3795.0
        h1_bars[-8]["high"] = 3835.0
        await client.post(
            "/tick",
            json={"account_id": ACCOUNT_ID, "symbol": "GOLDM#", "bid": 3695.0, "ask": 3695.3, "spread": 30},
            headers=AUTH_HEADERS,
        )
        await client.post(
            "/bars",
            json={
                "account_id": ACCOUNT_ID,
                "symbol": "GOLDM#",
                "timeframe": "H1",
                "bar_close_event": True,
                "closed_bar_time": h1_bars[-2]["time"],
                "bars": h1_bars,
            },
            headers=AUTH_HEADERS,
        )
        await _wait_until(lambda: store.get_active_plan(ACCOUNT_ID, "GOLDM#"))

        active_plan = await store.get_active_plan(ACCOUNT_ID, "GOLDM#")
        assert active_plan is not None
        assert active_plan["bias"] == "buy"
        plan_id = str(active_plan["plan_id"])
        zone_mid = round((float(active_plan["entry_zone_low"]) + float(active_plan["entry_zone_high"])) / 2.0, 2)
        gate_price = float(active_plan["plan_payload_json"]["gate_trigger_price"])
        inv_price = float(active_plan["invalidation_price"])
        sl_price = float(active_plan["stop_loss"])
        tp1_price = float(active_plan["take_profit_1"])
        tp2_price = float(active_plan["take_profit_2"])

        # ── 1) 宏观高危黑窗测试：通过驾驶舱开启黑窗 → 巡检层被 blocked_macro_blackout 拦截 ──
        add_bo = await client.post(
            f"/api/v1/agent/accounts/{ACCOUNT_ID}/actions",
            json={"action": "add_macro_blackout", "title": "US CPI Release", "currency": "USD", "duration_minutes": 30},
            headers=AUTH_HEADERS,
        )
        assert add_bo.status_code == 200
        bo_id = add_bo.json()["event"]["event_id"]

        m15_base = _generate_ohlcv_series(t0, 900, 15, zone_mid, 3.0)
        await client.post(
            "/tick",
            json={"account_id": ACCOUNT_ID, "symbol": "GOLDM#", "bid": zone_mid, "ask": zone_mid + 0.3, "spread": 30},
            headers=AUTH_HEADERS,
        )
        await client.post(
            "/bars",
            json={
                "account_id": ACCOUNT_ID,
                "symbol": "GOLDM#",
                "timeframe": "M15",
                "bar_close_event": True,
                "closed_bar_time": m15_base[-2]["time"],
                "bars": m15_base,
            },
            headers=AUTH_HEADERS,
        )
        expected_m15_bar = str(m15_base[-2]["time"])

        async def _find_m15_patrol_log() -> dict[str, Any] | None:
            rows = await store.list_patrol_logs(ACCOUNT_ID, "GOLDM#", limit=10)
            for row in rows:
                raw_details = row.get("details_json")
                details = json.loads(raw_details) if isinstance(raw_details, str) and raw_details else {}
                if str(details.get("bar_time") or "") == expected_m15_bar:
                    return row
            return None

        await _wait_until(_find_m15_patrol_log)
        m15_log = await _find_m15_patrol_log()
        assert m15_log is not None
        assert m15_log["action_taken"] == "blocked_macro_blackout"

        # 解除黑窗
        del_bo = await client.post(
            f"/api/v1/agent/accounts/{ACCOUNT_ID}/actions",
            json={"action": "delete_macro_blackout", "event_id": bo_id},
            headers=AUTH_HEADERS,
        )
        assert del_bo.status_code == 200 and del_bo.json()["deleted"] is True

        # ── 2) 阶梯闯关门禁解锁 + 巡检下发 60/40 拆单 SIGNAL ──
        m15_touch_gate = [
            *m15_base,
            {
                "time": m15_base[-1]["time"] + 900,
                "open": zone_mid,
                "high": gate_price + 1.5,  # 上影摸到门禁解锁！
                "low": zone_mid - 0.5,
                "close": zone_mid,
                "volume": 320,
            },
            {
                "time": m15_base[-1]["time"] + 1800,
                "open": zone_mid,
                "high": zone_mid + 0.1,
                "low": zone_mid - 0.1,
                "close": zone_mid,
                "volume": 3,
            },
        ]
        await client.post(
            "/bars",
            json={
                "account_id": ACCOUNT_ID,
                "symbol": "GOLDM#",
                "timeframe": "M15",
                "bar_close_event": True,
                "closed_bar_time": m15_touch_gate[-2]["time"],
                "bars": m15_touch_gate,
            },
            headers=AUTH_HEADERS,
        )
        await _wait_until(lambda: _has_command(store, ACCOUNT_ID, "SIGNAL"))

        poll_1 = (await client.post("/poll", json={"account_id": ACCOUNT_ID}, headers=AUTH_HEADERS)).json()
        signal_cmds = [c for c in poll_1["commands"] if c["action"] == "SIGNAL"]
        assert len(signal_cmds) == 1
        sig_cmd = signal_cmds[0]
        assert sig_cmd["tp_split"] is True
        assert sig_cmd["plan_id"] == plan_id

        # EA 回报 60/40 双腿成交：A=5001 (0.06 lots -> TP1), B=5002 (0.04 lots -> TP2)
        await client.post(
            "/order_result",
            json={
                "account_id": ACCOUNT_ID,
                "command_id": sig_cmd["command_id"],
                "result": "OK",
                "ticket": 5001,
                "error": "split;A=5001_0.06;B=5002_0.04",
            },
            headers=AUTH_HEADERS,
        )
        await asyncio.sleep(0.1)
        plan_after_fill = await store.get_strategy_plan(plan_id)
        assert plan_after_fill is not None
        assert set(plan_after_fill["active_tickets"]) == {5001, 5002}

        # ── 3) A 腿 #5001 触及 TP1 止盈平仓（MT5 dealTicket=990001 != position_id=5001）→ B 腿自动推保本 ──
        await client.post(
            "/tick",
            json={
                "account_id": ACCOUNT_ID,
                "symbol": "GOLDM#",
                "bid": tp1_price + 1.0,
                "ask": tp1_price + 1.3,
                "spread": 30,
            },
            headers=AUTH_HEADERS,
        )
        # 仅剩 B 腿 #5002 在途，止损仍在原亏损侧 sl_price
        await client.post(
            "/positions",
            json={
                "account_id": ACCOUNT_ID,
                "symbol": "GOLDM#",
                "positions": [
                    {
                        "ticket": 5002,
                        "symbol": "GOLDm#",
                        "type": "BUY",
                        "order_class": "market",
                        "lots": 0.04,
                        "open_price": zone_mid,
                        "sl": sl_price,
                        "tp": tp2_price,
                        "profit": 160.0,
                        "comment": "GB_ai_signal_S0_B",
                        "magic": 20250238,
                    }
                ],
            },
            headers=AUTH_HEADERS,
        )
        trade_payload = {
            "trades": [
                {
                    "account_id": ACCOUNT_ID,
                    "ticket": 990001,       # MT5 平仓 dealTicket
                    "position_id": 5001,    # MT5 原始持仓号匹配 active_tickets！
                    "comment": "GB_ai_signal_S0_A",
                    "magic": 20250238,
                    "symbol": "GOLDm#",
                    "side": "BUY",
                    "open_price": zone_mid,
                    "close_price": tp1_price,
                    "lots": 0.06,
                    "profit": 240.0,
                    "open_time": "2026.12.12 10:15:00",
                    "close_time": "2026.12.12 11:05:00",
                }
            ]
        }
        # 连续并发提交两次相同平仓历史，验证数据库级 dedupe_key 零重复写入！
        await asyncio.gather(
            client.post("/api/trade_history", json=trade_payload, headers=AUTH_HEADERS),
            client.post("/api/trade_history", json=trade_payload, headers=AUTH_HEADERS),
        )
        await _wait_until(
            lambda: store.get_recent_memory_logs(
                ACCOUNT_ID, "GOLDM#", limit=10, event_types=("trade_closed",)
            )
        )
        await _wait_until(lambda: _has_command(store, ACCOUNT_ID, "MODIFY", ticket=5002))

        # 检查 closed_trades 精确回填了 plan_id，且平仓记忆只有唯一 1 条、带 plan_id 与 R 倍数和 step-ladder 标签
        closed_rows = await store.list_closed_trades(ACCOUNT_ID, limit=10)
        assert closed_rows[0]["plan_id"] == plan_id
        assert closed_rows[0]["position_id"] == 5001

        outcome_mem = await store.get_recent_memory_logs(
            ACCOUNT_ID, "GOLDM#", limit=10, event_types=("trade_closed",)
        )
        assert len(outcome_mem) == 1, "并发双写必须被 dedupe_key 幂等拦截为唯一 1 条"
        assert outcome_mem[0]["plan_id"] == plan_id
        assert "step-ladder" in outcome_mem[0]["summary"]
        assert "R=" in outcome_mem[0]["summary"]

        # 检查 `/poll` 已自动收到将 B 腿 #5002 止损推到保本价的真实 MODIFY 指令（绝非 shadow_only！）
        poll_be = (await client.post("/poll", json={"account_id": ACCOUNT_ID}, headers=AUTH_HEADERS)).json()
        modify_cmds = [c for c in poll_be["commands"] if c["action"] == "MODIFY" and int(c["ticket"]) == 5002]
        assert len(modify_cmds) == 1
        assert float(modify_cmds[0]["new_sl"]) >= zone_mid
        assert modify_cmds[0]["source"] == "position_manager"

        # ── 4) 模拟连续 8 次整点例行 strategic_review 记忆写入，验证平仓记忆与战绩校准绝不被挤出！ ──
        for hr in range(8):
            await store.save_strategy_memory_log(
                {
                    "account_id": ACCOUNT_ID,
                    "symbol": "GOLDM#",
                    "plan_id": plan_id,
                    "event_type": "strategic_review",
                    "summary": f"[沿用有效剧本] 第 {hr + 1} 小时例行确认",
                }
            )
        run_ctx = await dual_rt.strategic_service.resolve_context(
            run_id="verify_dual_pool_ctx",
            account_id=ACCOUNT_ID,
            symbol="GOLDM#",
            timeframe="H1",
            bar_time=t0 + 36000,
        )
        assert "#990001" in run_ctx.memory_prompt, "8 次整点 keep 后平仓盈亏记忆仍须保留在双轨池中"
        assert "[CALIBRATION]" in run_ctx.memory_prompt
        assert "step-ladder:1/1(100%)" in run_ctx.memory_prompt

        # ── 5) 验证 5 位小数外汇 EURUSDm# 平仓记忆不会退化为 :.2f ──
        await client.post(
            "/api/trade_history",
            json={
                "trades": [
                    {
                        "account_id": ACCOUNT_ID,
                        "ticket": 990002,
                        "position_id": 6101,
                        "comment": "GB_ai_signal_FX",
                        "magic": 20250238,
                        "symbol": "EURUSDm#",
                        "side": "BUY",
                        "open_price": 1.08452,
                        "close_price": 1.08937,
                        "lots": 0.10,
                        "profit": 48.50,
                        "open_time": "2026.12.12 12:00:00",
                        "close_time": "2026.12.12 13:30:00",
                    }
                ]
            },
            headers=AUTH_HEADERS,
        )
        fx_mem = await store.get_recent_memory_logs(ACCOUNT_ID, "EURUSDM#", limit=5)
        assert len(fx_mem) == 1
        assert "1.08452->1.08937" in fx_mem[0]["summary"]

        # ── 6) 验证收盘跌破 invalidation_price 时：同时撤挂单 + 自动 CLOSE 在途风险单 + 触发即时战略重评 ──
        await client.post(
            "/positions",
            json={
                "account_id": ACCOUNT_ID,
                "symbol": "GOLDM#",
                "positions": [
                    {
                        "ticket": 5002,
                        "symbol": "GOLDm#",
                        "type": "BUY",
                        "order_class": "market",
                        "lots": 0.04,
                        "open_price": zone_mid,
                        "sl": sl_price,
                        "tp": tp2_price,
                        "profit": -95.0,
                        "comment": "GB_ai_signal_S0_B",
                        "magic": 20250238,
                    },
                    {
                        "ticket": 5009,
                        "symbol": "GOLDm#",
                        "type": "BUY_LIMIT",
                        "order_class": "pending",
                        "lots": 0.05,
                        "open_price": inv_price + 1.0,
                        "sl": sl_price,
                        "tp": tp1_price,
                        "profit": 0.0,
                        "comment": "GB_ai_signal_PEND",
                        "magic": 20250238,
                    },
                ],
            },
            headers=AUTH_HEADERS,
        )
        # 预设失效后即时战略重评将翻空（SELL），顺带准备验证反手平仓能力
        next_strategic_proposal.clear()
        next_strategic_proposal.update(
            {
                "active_plan_status": "none",
                "bias": "hold",
                "confidence": 70,
                "summary": "跌破结构前提后即时重评转为观望",
            }
        )
        breach_close = round(inv_price - 3.0, 2)
        m15_breach = [
            *m15_touch_gate,
            {
                "time": m15_touch_gate[-1]["time"] + 900,
                "open": inv_price + 2.0,
                "high": inv_price + 2.5,
                "low": breach_close - 1.0,
                "close": breach_close,
                "volume": 900,
            },
            {
                "time": m15_touch_gate[-1]["time"] + 1800,
                "open": breach_close,
                "high": breach_close + 0.1,
                "low": breach_close - 0.1,
                "close": breach_close,
                "volume": 2,
            },
        ]
        await client.post(
            "/tick",
            json={
                "account_id": ACCOUNT_ID,
                "symbol": "GOLDM#",
                "bid": breach_close,
                "ask": breach_close + 0.3,
                "spread": 30,
            },
            headers=AUTH_HEADERS,
        )
        await client.post(
            "/bars",
            json={
                "account_id": ACCOUNT_ID,
                "symbol": "GOLDM#",
                "timeframe": "M15",
                "bar_close_event": True,
                "closed_bar_time": m15_breach[-2]["time"],
                "bars": m15_breach,
            },
            headers=AUTH_HEADERS,
        )
        await _wait_until(
            lambda: _active_plan_changed(store, ACCOUNT_ID, "GOLDM#", plan_id)
        )

        poll_inv = (await client.post("/poll", json={"account_id": ACCOUNT_ID}, headers=AUTH_HEADERS)).json()
        inv_actions = {(c["action"], int(c["ticket"])) for c in poll_inv["commands"]}
        assert ("CANCEL_PENDING", 5009) in inv_actions, "跌破失效位必须撤掉未成交挂单"
        assert ("CLOSE", 5002) in inv_actions, "跌破失效位必须自动平掉归属该剧本的在途风险单"

        # 并且盘中即时战略重评已自动跑完生成新观望剧本！
        re_evaluated_plan = await store.get_active_plan(ACCOUNT_ID, "GOLDM#")
        assert re_evaluated_plan is not None
        assert re_evaluated_plan["plan_id"] != plan_id
        assert re_evaluated_plan["bias"] == "hold"

        # ── 7) 验证战略层明确反手（持有 BUY #8001 时战略新出 SELL 剧本）自动下发 CLOSE 平掉反向旧仓 ──
        await client.post(
            "/positions",
            json={
                "account_id": ACCOUNT_ID,
                "symbol": "GOLDM#",
                "positions": [
                    {
                        "ticket": 8001,
                        "symbol": "GOLDm#",
                        "type": "BUY",
                        "order_class": "market",
                        "lots": 0.05,
                        "open_price": 3710.0,
                        "sl": 3670.0,
                        "tp": 3760.0,
                        "profit": -20.0,
                        "comment": "GB_ai_signal_OLD_LONG",
                        "magic": 20250238,
                    }
                ],
            },
            headers=AUTH_HEADERS,
        )
        next_strategic_proposal.clear()
        next_strategic_proposal.update(
            {
                "active_plan_status": "invalidate",
                "bias": "sell",
                "confidence": 83,
                "summary": "空头破位反手做空",
                "entry_zone_low": 3770.0,
                "entry_zone_high": 3776.0,
                "stop_loss": 3836.5,
                "take_profit_1": 3705.0,
                "take_profit_2": 3686.0,
                "invalidation_price": 3835.0,
                "allowed_order_types": ["SELL_LIMIT", "MARKET"],
                "sl_basis": "H1_SWING_HIGH @ 3835.0",
                "tp_basis": "H1_SWING_LOW @ 3686.0",
            }
        )
        # 通过驾驶舱 API 手动触发战略重评（同时验证驾驶舱 trigger_strategic_review 动作）
        # 先把 proposal 锚点对齐当前候选结构最高/最低位以确保 validator 100% 放行
        mc_now = await dual_rt.htf_cache.get_or_refresh_context(ACCOUNT_ID, "GOLDM#")
        uniq_map: dict[float, dict[str, Any]] = {}
        for item in mc_now["candidate_structures"]:
            pv = round(float(item["price"]), 5)
            if pv > 0 and pv not in uniq_map:
                uniq_map[pv] = item
        sorted_c = [uniq_map[k] for k in sorted(uniq_map.keys())]
        hi_c, lo_c2, lo_c1 = sorted_c[-1], sorted_c[1], sorted_c[0]
        ez_hi = round(float(hi_c["price"]) - 10.0, 2)
        ez_lo = round(ez_hi - 4.0, 2)
        next_strategic_proposal.update(
            {
                "entry_zone_low": ez_lo,
                "entry_zone_high": ez_hi,
                "stop_loss": round(float(hi_c["price"]) + 1.5, 2),
                "invalidation_price": float(hi_c["price"]),
                "take_profit_1": float(lo_c2["price"]),
                "take_profit_2": float(lo_c1["price"]),
                "sl_basis": f"{hi_c['id']} @ {hi_c['price']}",
                "tp_basis": f"{lo_c2['id']} @ {lo_c2['price']} / {lo_c1['id']} @ {lo_c1['price']}",
            }
        )

        trig_res = await client.post(
            f"/api/v1/agent/accounts/{ACCOUNT_ID}/actions",
            json={"action": "trigger_strategic_review", "symbol": "GOLDM#", "timeframe": "H1"},
            headers=AUTH_HEADERS,
        )
        assert trig_res.status_code == 200
        assert trig_res.json()["result"]["plan"]["bias"] == "sell"
        assert 8001 in trig_res.json()["result"]["closed_reverse_tickets"]

        poll_rev = (await client.post("/poll", json={"account_id": ACCOUNT_ID}, headers=AUTH_HEADERS)).json()
        rev_close = [c for c in poll_rev["commands"] if c["action"] == "CLOSE" and int(c["ticket"]) == 8001]
        assert len(rev_close) == 1
        assert rev_close[0]["reason"] == "strategic_reversal_to_sell"

        # ── 8) 验证驾驶舱全局 Overview、多品种 Account Cockpit 查询与手动一键作废剧本 ──
        ov_res = await client.get("/api/v1/agent/overview", headers=AUTH_HEADERS)
        assert ov_res.status_code == 200
        ov_data = ov_res.json()
        assert ov_data["architecture_mode"] == "dual_layer"
        assert ov_data["summary"]["ai_closed_trades"] >= 2
        assert ov_data["summary"]["ai_win_rate_pct"] == 100.0

        ck_gold = await client.get(
            f"/api/v1/agent/accounts/{ACCOUNT_ID}?symbol=GOLDM%23", headers=AUTH_HEADERS
        )
        assert ck_gold.status_code == 200
        ck_data = ck_gold.json()
        assert "GOLDM#" in ck_data["symbols"]
        assert ck_data["active_plan"]["bias"] == "sell"
        assert len(ck_data["traces"]) >= 1
        assert ck_data["memory"]["calibration"]["sample_size"] >= 1

        inv_manual = await client.post(
            f"/api/v1/agent/accounts/{ACCOUNT_ID}/actions",
            json={"action": "invalidate_active_plan", "symbol": "GOLDM#", "reason": "E2E人工一键熔断"},
            headers=AUTH_HEADERS,
        )
        assert inv_manual.status_code == 200
        assert inv_manual.json()["invalidated"] is True
        assert await store.get_active_plan(ACCOUNT_ID, "GOLDM#") is None

    await dual_rt.shutdown()
    await store.close()
