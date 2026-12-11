"""战略层主服务与 `/_internal/pi/*` 8 回调路由测试（Spec §2.1 / §4.2 / §6）。"""

from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from backend.agents.tools.pi_client import PiClient, PiClientConfig
from backend.persistence.store import EaStore, create_in_memory_store
from backend.services.strategy.htf_cache import HtfStructureRefreshService
from backend.services.strategy.internal_routes import create_pi_internal_router
from backend.services.strategy.plan_cache import StrategyPlanStateManager
from backend.services.strategy.service import StrategicReviewService


@pytest.fixture
async def store() -> AsyncIterator[EaStore]:
    inst = create_in_memory_store()
    yield inst
    await inst.close()


async def _seed_multi_tf_bars(store: EaStore, account_id: str, symbol: str) -> None:
    now = int(time.time()) - 86400
    for tf, step in (("D1", 86400), ("H4", 14400), ("H1", 3600), ("M15", 900)):
        bars: list[dict[str, Any]] = []
        base = 2970.0
        for i in range(60):
            o = base + (i % 7) * 2.0
            h = o + 12.0 + (i % 5) * 3.0
            low = o - 8.0 - (i % 4) * 2.0
            c = o + 3.0
            bars.append(
                {
                    "time": now + i * step,
                    "open": o,
                    "high": h,
                    "low": low,
                    "close": c,
                    "volume": 100 + i,
                    "ema20": 2985.0,
                    "ema50": 2975.0,
                    "adx": 28.0,
                    "rsi": 55.0,
                    "atr": 12.0,
                }
            )
        await store.upsert_market_bars(account_id, symbol, tf, bars)
    await store.save_tick(
        {"account_id": account_id, "symbol": symbol, "bid": 2998.0, "ask": 2998.5, "spread": 5.0}
    )
    await store.save_heartbeat(
        {
            "account_id": account_id,
            "balance": 10000.0,
            "equity": 10000.0,
            "margin": 0.0,
            "free_margin": 10000.0,
            "market_open": True,
            "is_trade_allowed": True,
        }
    )


def _make_mock_clients(
    *,
    strategic_plan_body: dict[str, Any] | None = None,
    strategic_status: int = 200,
) -> tuple[PiClient, PiClient]:
    def strategic_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/agent/strategic":
            if strategic_status != 200:
                return httpx.Response(strategic_status, json={"error": "timeout"})
            return httpx.Response(200, json={"plan": strategic_plan_body, "terminate": True})
        return httpx.Response(404, json={"error": "not_found"})

    def fast_handler(_request: httpx.Request) -> httpx.Response:
        content = json.dumps(
            {
                "trend": "bullish",
                "confidence": 80,
                "summary": "结构偏多",
                "recommendation": "PROCEED",
            },
            ensure_ascii=False,
        )
        return httpx.Response(
            200,
            json={
                "model": "deepseek-v4.1-flash",
                "content": content,
                "stopReason": "stop",
                "usage": {"inputTokens": 10, "outputTokens": 10},
            },
        )

    s_client = PiClient(
        PiClientConfig(base_url="http://pi.local", main_model="qwen4-max"),
        transport=httpx.MockTransport(strategic_handler),
    )
    f_client = PiClient(
        PiClientConfig(base_url="http://pi.local", main_model="deepseek-v4.1-flash"),
        transport=httpx.MockTransport(fast_handler),
    )
    return s_client, f_client


async def test_internal_routes_auth_and_all_8_endpoints(store: EaStore) -> None:
    await _seed_multi_tf_bars(store, "acc-1", "XAUUSD")
    state_mgr = StrategyPlanStateManager(store)
    htf = HtfStructureRefreshService(store)
    s_client, f_client = _make_mock_clients()
    svc = StrategicReviewService(
        store=store, state_manager=state_mgr, pi_client=s_client, htf_cache=htf
    )
    secret = "s" * 32
    router = create_pi_internal_router(
        strategic_service=svc, specialist_client=f_client, shared_secret=secret
    )
    app = FastAPI()
    app.include_router(router)

    ctx = await svc.resolve_context(
        run_id="run-1", account_id="acc-1", symbol="XAUUSD", timeframe="H1", bar_time=1700000000
    )
    struct_id = ctx.candidate_structures[0]["id"]
    base_body = {
        "run_id": "run-1",
        "account_id": "acc-1",
        "symbol": "XAUUSD",
        "timeframe": "H1",
        "bar_time": 1700000000,
    }

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        # 鉴权拒绝
        unauth = await client.post("/_internal/pi/market-context", json=base_body)
        assert unauth.status_code == 401

        headers = {"X-Pi-Runtime-Secret": secret}
        for endpoint in (
            "market-context",
            "memory",
            "live-state",
            "specialists/technical",
            "specialists/sr",
            "specialists/risk",
        ):
            resp = await client.post(f"/_internal/pi/{endpoint}", json=base_body, headers=headers)
            assert resp.status_code == 200, f"{endpoint} failed: {resp.text}"

        # mao_arbitrator 仲裁环节已移除
        removed = await client.post("/_internal/pi/specialists/arbitration", json=base_body, headers=headers)
        assert removed.status_code == 404

        # 公式化拒绝（422）
        bad_submit = await client.post(
            "/_internal/pi/submit-strategy-plan",
            json={
                **base_body,
                "input": {
                    "bias": "buy",
                    "confidence": 80,
                    "entry_zone_low": 2990.0,
                    "entry_zone_high": 3000.0,
                    "stop_loss": 2970.0,
                    "take_profit_1": 3040.0,
                    "take_profit_2": 3060.0,
                    "invalidation_price": 2965.0,
                    "sl_basis": f"{struct_id} 2.0 x ATR",
                    "tp_basis": f"{struct_id} target",
                },
            },
            headers=headers,
        )
        assert bad_submit.status_code == 422
        assert bad_submit.json()["passed"] is False

        # 合法提交（200）
        good_submit = await client.post(
            "/_internal/pi/submit-strategy-plan",
            json={
                **base_body,
                "input": {
                    "bias": "buy",
                    "confidence": 85,
                    "entry_zone_low": 2990.0,
                    "entry_zone_high": 3000.0,
                    "stop_loss": 2970.0,
                    "take_profit_1": 3040.0,
                    "take_profit_2": 3060.0,
                    "invalidation_price": 2965.0,
                    "sl_basis": f"{struct_id} @ 2970.0",
                    "tp_basis": f"{struct_id} @ 3060.0",
                },
            },
            headers=headers,
        )
        assert good_submit.status_code == 200
        assert good_submit.json()["passed"] is True

    await s_client.close()
    await f_client.close()


async def test_strategic_review_supersedes_cancels_pending_or_triggers_catchup(
    store: EaStore,
) -> None:
    await _seed_multi_tf_bars(store, "acc-1", "XAUUSD")
    state_mgr = StrategyPlanStateManager(store)
    htf = HtfStructureRefreshService(store)

    now = int(time.time())
    old_plan = {
        "plan_id": "plan_ACC-1_XAUUSD_H1_100",
        "account_id": "ACC-1",
        "symbol": "XAUUSD",
        "timeframe": "H1",
        "bar_time": now - 7200,
        "status": "active",
        "bias": "buy",
        "confidence": 75,
        "entry_zone_low": 2980.0,
        "entry_zone_high": 2995.0,
        "allowed_order_types": ["BUY_LIMIT"],
        "stop_loss": 2960.0,
        "take_profit_1": 3030.0,
        "take_profit_2": 3060.0,
        "invalidation_price": 2955.0,
        "sl_basis": "H1_SWING_LOW",
        "tp_basis": "H1_SWING_HIGH",
        "max_orders": 1,
        "orders_placed": 1,
        "active_tickets": [1001, 1002],
        "expires_at": now + 3600,
    }
    await store.save_strategy_plan(old_plan)

    new_plan_payload = {
        "bias": "sell",
        "confidence": 82,
        "entry_zone_low": 3000.0,
        "entry_zone_high": 3010.0,
        "allowed_order_types": ["MARKET", "SELL_LIMIT"],
        "stop_loss": 3030.0,
        "take_profit_1": 2970.0,
        "take_profit_2": 2940.0,
        "invalidation_price": 3035.0,
        "sl_basis": "H1_SWING_HIGH @ 3030",
        "tp_basis": "H1_SWING_LOW @ 2970/2940",
        "summary": "H1 收线转空剧本",
    }
    catchups: list[tuple[str, str]] = []

    async def fake_catchup(acc: str, sym: str) -> None:
        catchups.append((acc, sym))

    s_client, f_client = _make_mock_clients(strategic_plan_body=new_plan_payload)
    svc = StrategicReviewService(
        store=store,
        state_manager=state_mgr,
        pi_client=s_client,
        htf_cache=htf,
        on_patrol_catchup=fake_catchup,
    )

    res1 = await svc.run_review("acc-1", "XAUUSD", "H1", str(now - 3600))
    assert res1["status"] == "ok"
    assert res1["superseded_count"] == 1
    assert set(res1["cancelled_pending_tickets"]) == {1001, 1002}
    # 有撤单在途，不得立即补跑巡检（防 duplicate_pending）
    assert res1["patrol_catchup_triggered"] is False
    assert catchups == []

    cmds = await store.list_commands("acc-1")
    cancel_tickets = {c.get("ticket") for c in cmds if c.get("action") == "CANCEL_PENDING"}
    assert cancel_tickets == {1001, 1002}

    # 无残留挂单时，再刷新一次且清空挂单记录 → 触发异步补跑巡检
    res2 = await svc.run_review("acc-1", "XAUUSD", "H1", str(now))
    assert res2["status"] == "ok"
    assert res2["cancelled_pending_tickets"] == []
    assert res2["patrol_catchup_triggered"] is True
    for task in list(svc._bg_tasks):
        await task
    assert catchups == [("acc-1", "XAUUSD")]

    await s_client.close()
    await f_client.close()


async def test_plan_expires_at_uses_three_trading_days_hard_cap(store: EaStore) -> None:
    """战略剧本的过期由 AI 判定，硬上限为 3 个开盘日（跳过周六/周日），
    且跨日切/周末休市时以 max(收线真实 UTC, 当前 UTC) 起算，避免提前过期。
    """
    from datetime import UTC, datetime

    from backend.persistence.strategy_support import compute_plan_max_expires_at

    await _seed_multi_tf_bars(store, "acc-1", "XAUUSD")
    server_now = datetime.fromtimestamp(time.time() + 7200, UTC).strftime("%Y.%m.%d %H:%M")
    await store.save_heartbeat(
        {
            "account_id": "acc-1",
            "balance": 10000.0,
            "equity": 10000.0,
            "market_open": True,
            "is_trade_allowed": True,
            "server_time": server_now,
        }
    )

    state_mgr = StrategyPlanStateManager(store)
    htf = HtfStructureRefreshService(store)
    plan_payload = {
        "bias": "hold",
        "confidence": 60,
        "summary": "震荡",
    }
    s_client, f_client = _make_mock_clients(strategic_plan_body=plan_payload)
    svc = StrategicReviewService(
        store=store, state_manager=state_mgr, pi_client=s_client, htf_cache=htf
    )

    before = int(time.time())
    # 模拟跨 1 小时日切：bar_time 对应 2 小时前的收线，不应导致剧本提前过期
    bar_time = before + 7200 - 3 * 3600
    res = await svc.run_review("acc-1", "XAUUSD", "H1", str(bar_time))
    after = int(time.time())
    assert res["status"] == "ok"

    plan = await store.get_strategy_plan(f"plan_ACC-1_XAUUSD_H1_{bar_time}")
    assert plan is not None
    expected_min = compute_plan_max_expires_at(before, trading_days=3, utc_offset_seconds=7200)
    expected_max = compute_plan_max_expires_at(after, trading_days=3, utc_offset_seconds=7200)
    assert expected_min <= int(plan["expires_at"]) <= expected_max

    await s_client.close()
    await f_client.close()


def test_compute_plan_max_expires_at_skips_weekends() -> None:
    from datetime import UTC, datetime

    from backend.persistence.strategy_support import compute_plan_max_expires_at

    # 周一 10:00 UTC + 3 个开盘日 = 周四 10:00 UTC (+72h)
    mon = int(datetime(2026, 12, 7, 10, 0, tzinfo=UTC).timestamp())
    thu = int(datetime(2026, 12, 10, 10, 0, tzinfo=UTC).timestamp())
    assert compute_plan_max_expires_at(mon, trading_days=3) == thu

    # 周四 10:00 UTC + 3 个开盘日 = 下周二 10:00 UTC（跳过周六/周日，+120h）
    tue = int(datetime(2026, 12, 15, 10, 0, tzinfo=UTC).timestamp())
    assert compute_plan_max_expires_at(thu, trading_days=3) == tue

    # 周日 23:05 UTC 在 UTC+2 券商时间已是周一 01:05 → +3 个开盘日 = 周三 23:05 UTC（+72h）
    sun_open = int(datetime(2026, 12, 13, 23, 5, tzinfo=UTC).timestamp())
    wed_open = int(datetime(2026, 12, 16, 23, 5, tzinfo=UTC).timestamp())
    assert compute_plan_max_expires_at(sun_open, trading_days=3, utc_offset_seconds=7200) == wed_open


async def test_strategic_review_submits_active_plan_and_keeps_when_ai_decides_keep(
    store: EaStore,
) -> None:
    """每次 AI 分析把当前有效剧本提交给 AI；AI 判定仍有效(keep)时保留原剧本、不撤挂单、不延长 3 日上限，
    且账户浮亏不传导至 live_state/AI 分析。"""
    await _seed_multi_tf_bars(store, "acc-1", "XAUUSD")
    await store.save_heartbeat(
        {
            "account_id": "acc-1",
            "balance": 1874.45,
            "equity": 755.55,
            "margin": 6.4,
            "free_margin": 749.15,
            "market_open": True,
            "is_trade_allowed": True,
        }
    )

    state_mgr = StrategyPlanStateManager(store)
    htf = HtfStructureRefreshService(store)
    now = int(time.time())
    orig_expires = now + 2 * 86400
    existing_plan = {
        "plan_id": "plan_ACC-1_XAUUSD_H1_keepme",
        "account_id": "ACC-1",
        "symbol": "XAUUSD",
        "timeframe": "H1",
        "bar_time": now - 3600,
        "status": "active",
        "bias": "buy",
        "confidence": 82,
        "entry_zone_low": 2980.0,
        "entry_zone_high": 2995.0,
        "allowed_order_types": ["BUY_LIMIT"],
        "stop_loss": 2960.0,
        "take_profit_1": 3030.0,
        "take_profit_2": 3060.0,
        "invalidation_price": 2955.0,
        "sl_basis": "H1_SWING_LOW",
        "tp_basis": "H1_SWING_HIGH",
        "max_orders": 1,
        "orders_placed": 1,
        "active_tickets": [1001, 1002],
        "expires_at": orig_expires,
        "plan_payload_json": {"summary": "原看多结构有效"},
    }
    await store.save_strategy_plan(existing_plan)

    captured_requests: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        captured_requests.append(body)
        return httpx.Response(
            200,
            json={
                "plan": {
                    "active_plan_status": "keep",
                    "bias": "buy",
                    "confidence": 80,
                    "summary": "结构未破，原多头剧本继续有效",
                },
                "terminate": True,
            },
        )

    s_client = PiClient(
        PiClientConfig(base_url="http://pi.local", main_model="qwen4-max"),
        transport=httpx.MockTransport(handler),
    )
    svc = StrategicReviewService(
        store=store, state_manager=state_mgr, pi_client=s_client, htf_cache=htf
    )

    # 校验 resolve_context 不传导浮亏且携带 active_plan
    ctx_probe = await svc.resolve_context(
        account_id="acc-1", symbol="XAUUSD", timeframe="H1", bar_time=now
    )
    assert ctx_probe.live_state["active_plan"]["plan_id"] == "plan_ACC-1_XAUUSD_H1_keepme"
    assert ctx_probe.live_state["account"]["balance"] == 1874.45
    assert ctx_probe.live_state["account"]["equity"] == 1874.45

    res = await svc.run_review("acc-1", "XAUUSD", "H1", str(now))
    assert res["status"] == "ok"
    assert res["kept_existing_plan"] is True
    assert res["plan"]["plan_id"] == "plan_ACC-1_XAUUSD_H1_keepme"
    assert int(res["plan"]["expires_at"]) == orig_expires
    assert res["cancelled_pending_tickets"] == []

    # prompt 中已向 AI 提交有效剧本且指示不考虑浮亏
    assert len(captured_requests) == 1
    assert "plan_ACC-1_XAUUSD_H1_keepme" in captured_requests[0]["prompt"]
    assert "不需要考虑账户浮亏" in captured_requests[0]["prompt"]

    # DB 与缓存中旧剧本仍为 active，且未下发撤单指令
    active = await state_mgr.get_active_plan("acc-1", "XAUUSD")
    assert active is not None and active["plan_id"] == "plan_ACC-1_XAUUSD_H1_keepme"
    assert active["status"] == "active"
    assert await state_mgr.is_refreshing("acc-1", "XAUUSD") is False
    assert [c for c in await store.list_commands("acc-1") if c.get("action") == "CANCEL_PENDING"] == []

    await s_client.close()


async def test_strategic_review_marks_plan_invalidated_when_ai_decides_invalidate(
    store: EaStore,
) -> None:
    """AI 判定当前有效剧本已失效(invalidate)时，修改原剧本状态为 invalidated 并撤销残留挂单。"""
    await _seed_multi_tf_bars(store, "acc-1", "XAUUSD")
    state_mgr = StrategyPlanStateManager(store)
    htf = HtfStructureRefreshService(store)
    now = int(time.time())
    old_plan = {
        "plan_id": "plan_ACC-1_XAUUSD_H1_oldinv",
        "account_id": "ACC-1",
        "symbol": "XAUUSD",
        "timeframe": "H1",
        "bar_time": now - 7200,
        "status": "active",
        "bias": "buy",
        "confidence": 75,
        "entry_zone_low": 2980.0,
        "entry_zone_high": 2995.0,
        "allowed_order_types": ["BUY_LIMIT"],
        "stop_loss": 2960.0,
        "take_profit_1": 3030.0,
        "take_profit_2": 3060.0,
        "invalidation_price": 2955.0,
        "sl_basis": "H1_SWING_LOW",
        "tp_basis": "H1_SWING_HIGH",
        "max_orders": 1,
        "orders_placed": 1,
        "active_tickets": [2001],
        "expires_at": now + 86400,
    }
    await store.save_strategy_plan(old_plan)

    s_client, f_client = _make_mock_clients(
        strategic_plan_body={
            "active_plan_status": "invalidate",
            "bias": "hold",
            "confidence": 70,
            "summary": "多头结构已破坏，原剧本失效并转观望",
        }
    )
    svc = StrategicReviewService(
        store=store, state_manager=state_mgr, pi_client=s_client, htf_cache=htf
    )
    res = await svc.run_review("acc-1", "XAUUSD", "H1", str(now))
    assert res["status"] == "ok"
    assert res["kept_existing_plan"] is False
    assert res["previous_plan_status"] == "invalidated"
    assert res["cancelled_pending_tickets"] == [2001]

    old_after = await store.get_strategy_plan("plan_ACC-1_XAUUSD_H1_oldinv")
    assert old_after is not None and old_after["status"] == "invalidated"

    active = await state_mgr.get_active_plan("acc-1", "XAUUSD")
    assert active is not None and active["bias"] == "hold"

    # 无有效剧本时，提交 active_plan_status=keep 必须被校验拒绝
    await store.update_strategy_plan_status(active["plan_id"], "invalidated")
    verdict = await svc.validate_submission(
        account_id="acc-1",
        symbol="XAUUSD",
        proposal={"active_plan_status": "keep", "bias": "hold", "confidence": 60, "summary": "keep"},
    )
    assert verdict["passed"] is False

    await s_client.close()
    await f_client.close()


async def test_strategic_review_failure_is_persisted_as_memory_log(store: EaStore) -> None:
    """战略分析失败必须落 strategy_memory_logs —— 应用日志不进 docker logs，
    只有 _logger.exception 等于完全不可见（2026-12-10 00:00 SILVERM 刷新失败无法回溯）。"""
    await _seed_multi_tf_bars(store, "acc-1", "XAUUSD")
    state_mgr = StrategyPlanStateManager(store)
    htf = HtfStructureRefreshService(store)

    captured: list[dict[str, Any]] = []
    original = store.save_strategy_memory_log

    async def spy(log: dict[str, Any]) -> None:
        captured.append(dict(log))
        await original(log)

    store.save_strategy_memory_log = spy  # type: ignore[method-assign]

    s_client, f_client = _make_mock_clients(strategic_status=500)
    svc = StrategicReviewService(
        store=store, state_manager=state_mgr, pi_client=s_client, htf_cache=htf
    )

    res = await svc.run_review("acc-1", "XAUUSD", "H1", str(int(time.time())))
    assert res["status"] == "error"

    events = [c for c in captured if c.get("event_type") == "strategic_review_failed"]
    assert len(events) == 1
    assert events[0]["symbol"] == "XAUUSD"
    assert "战略复盘失败" in events[0]["summary"]

    await s_client.close()
    await f_client.close()


async def test_strategic_review_failure_restores_previous_plan_and_clears_refreshing(
    store: EaStore,
) -> None:
    await _seed_multi_tf_bars(store, "acc-1", "XAUUSD")
    state_mgr = StrategyPlanStateManager(store)
    htf = HtfStructureRefreshService(store)

    now = int(time.time())
    prev_plan = {
        "plan_id": "plan_ACC-1_XAUUSD_H1_50",
        "account_id": "ACC-1",
        "symbol": "XAUUSD",
        "timeframe": "H1",
        "bar_time": now - 7200,
        "status": "active",
        "bias": "buy",
        "confidence": 80,
        "entry_zone_low": 2980.0,
        "entry_zone_high": 2995.0,
        "allowed_order_types": ["MARKET"],
        "stop_loss": 2960.0,
        "take_profit_1": 3030.0,
        "take_profit_2": 3060.0,
        "invalidation_price": 2955.0,
        "sl_basis": "H1_SWING_LOW",
        "tp_basis": "H1_SWING_HIGH",
        "expires_at": now + 3600,
    }
    await store.save_strategy_plan(prev_plan)

    s_client, f_client = _make_mock_clients(strategic_status=504)
    svc = StrategicReviewService(
        store=store, state_manager=state_mgr, pi_client=s_client, htf_cache=htf
    )
    res = await svc.run_review("acc-1", "XAUUSD", "H1", str(now))
    assert res["status"] == "error"
    assert res["restored_plan_id"] == "plan_ACC-1_XAUUSD_H1_50"
    assert await state_mgr.is_refreshing("acc-1", "XAUUSD") is False
    restored = await state_mgr.get_active_plan("acc-1", "XAUUSD")
    assert restored is not None and restored["status"] == "active"

    await s_client.close()
    await f_client.close()


async def test_strategic_run_id_sanitizes_broker_symbol_suffix(store: EaStore) -> None:
    """经纪商品种名带 '#'（GOLDM# / SILVERM#）时，run_id 仍必须是 pi-runtime 允许的字符集。

    pi-runtime 用 /^[\\w-]{1,128}$/ 校验 run_id，'#' 会让整个战略请求 400
    invalid_strategic_request，战略层永远跑不起来（生产 81124211 实测）。
    """
    import re

    await _seed_multi_tf_bars(store, "acc-1", "GOLDM#")
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        return httpx.Response(500, json={"error": "stop_after_capture"})

    s_client = PiClient(
        PiClientConfig(base_url="http://pi.local", main_model="qwen4-max"),
        transport=httpx.MockTransport(handler),
    )
    f_client = PiClient(
        PiClientConfig(base_url="http://pi.local", main_model="deepseek-v4.1-flash"),
        transport=httpx.MockTransport(handler),
    )
    svc = StrategicReviewService(
        store=store,
        state_manager=StrategyPlanStateManager(store),
        pi_client=s_client,
        htf_cache=HtfStructureRefreshService(store),
    )
    try:
        await svc.run_review("acc-1", "GOLDM#", "H1", str(int(time.time())))
    except Exception:  # noqa: BLE001 - 目的只是抓请求体
        pass

    assert captured, "pi-runtime 未收到 strategic 请求"
    run_id = captured[0]["run_id"]
    assert "#" not in run_id
    assert re.fullmatch(r"[\w-]{1,128}", run_id), run_id

    await s_client.close()
    await f_client.close()
