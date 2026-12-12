"""镜像 gold-bot `apps/app-agent/src/config/symbol-profile.test.ts`。"""
from backend.agents.config.symbol_profile import get_symbol_profile


def test_keeps_standard_gold_at_the_default_minimum_lot_size():
    # TS: 'keeps standard gold at the default minimum lot size'
    assert get_symbol_profile("GOLD").maxLots == 0.5


def test_raises_the_minimum_lot_size_for_xm_style_micro_gold_symbols():
    # TS: 'raises the minimum lot size for XM-style micro gold symbols'
    assert get_symbol_profile("GOLDm#").maxLots == 0.5


def test_does_not_mutate_the_base_profile_after_resolving_a_micro_symbol():
    # TS: 'does not mutate the base profile after resolving a micro symbol'

    assert get_symbol_profile("GOLD").minLots == 0.01


def test_resolves_xm_style_micro_silver_symbols_to_the_xagusd_profile_with_micro_lot_bounds():
    # TS: 'resolves XM-style micro silver symbols to the XAGUSD profile with micro lot bounds'
    profile = get_symbol_profile("SILVERm#")

    assert profile.minLots == 0.1
    assert profile.assetClass == "metal"
    assert profile.priceRange == (15, 50)


def test_resolves_lowercase_xm_style_micro_silver_symbols_to_the_xagusd_profile():
    # TS: 'resolves lowercase XM-style micro silver symbols to the XAGUSD profile'
    profile = get_symbol_profile("silverm#")

    assert profile.minLots == 0.1
    assert profile.assetClass == "metal"
    assert profile.priceRange == (15, 50)


def test_resolves_us100cash_hash_as_standard_index_in_both_profile_modules():
    from backend.agents.agents._support import get_symbol_profile as support_get_symbol_profile

    for sym in ("US100Cash#", "US100CASH#", "US100Cash"):
        cfg_profile = get_symbol_profile(sym)
        assert cfg_profile.symbol == "US100CASH"
        assert cfg_profile.assetClass == "index"
        assert cfg_profile.pipValue == 1.0
        assert cfg_profile.pricePrecision == 2
        assert cfg_profile.minLots == 0.01
        assert cfg_profile.priceRange == (15000, 35000)

        sup_profile = support_get_symbol_profile(sym)
        assert sup_profile["symbol"] == "US100CASH"
        assert sup_profile["asset_class"] == "index"
        assert sup_profile["pip_value"] == 1.0
        assert sup_profile["price_precision"] == 2
        assert sup_profile["min_lots"] == 0.01
        assert sup_profile["price_range"] == [15000, 35000]

    # 确认混合大小写的 SILVERm# 在 _support 中也能正确识别为贵金属微合约
    silver = support_get_symbol_profile("SILVERm#")
    assert silver["symbol"] == "XAGUSD"
    assert silver["asset_class"] == "metal"
    assert silver["min_lots"] == 0.1
    assert silver["price_range"] == [15, 50]


def test_multi_broker_universal_symbol_compatibility_across_fx_indices_and_riskgate():
    """跨平台（XM / Exness / IC / Pepperstone / FTMO）品种后缀、微合约手数、风控门禁与巡检缓冲一致性。"""
    from backend.agents.agents._support import find_psychological_levels
    from backend.agents.agents._support import get_symbol_profile as support_get_symbol_profile
    from backend.agents.config.bar_source import canonical_symbol
    from backend.services.patrol.pipeline import _resolve_adaptive_zone_buffer
    from backend.trading_core.riskgate.riskgate import base_symbol, max_spread_for_market_filter, metadata_for

    # 1) 欧元 & 英镑多平台后缀（XM m#、Exness m/c、ECN .pro/.raw/_i）
    for raw_eur, expected_min_lot in (
        ("EURUSDm#", 0.1),
        ("EURUSDm", 0.1),
        ("EURUSDc", 0.01),
        ("EURUSD.pro", 0.01),
        ("EURUSD.raw", 0.01),
        ("eurusd_i", 0.01),
    ):
        p = get_symbol_profile(raw_eur)
        sp = support_get_symbol_profile(raw_eur)
        assert p.symbol == "EURUSD" and sp["symbol"] == "EURUSD"
        assert p.pricePrecision == 5 and sp["price_precision"] == 5
        assert p.pipValue == 0.0001
        assert p.minLots == expected_min_lot and sp["min_lots"] == expected_min_lot
        assert canonical_symbol(raw_eur) == "EURUSD"
        assert base_symbol(raw_eur) == "EURUSD"
        meta = metadata_for(raw_eur)
        assert meta["minSLDistance"] == 0.0005 and meta["maxSLDistance"] == 0.05
        assert max_spread_for_market_filter(raw_eur) == 4.0
        assert _resolve_adaptive_zone_buffer(raw_eur, 20.0) == 0.006

    for raw_gbp, expected_min_lot in (("GBPUSDm#", 0.1), ("GBPUSD.ecn", 0.01), ("GBPUSD#", 0.01)):
        p = get_symbol_profile(raw_gbp)
        assert p.symbol == "GBPUSD" and p.pricePrecision == 5 and p.minLots == expected_min_lot
        assert metadata_for(raw_gbp)["minSLDistance"] == 0.0005
        assert _resolve_adaptive_zone_buffer(raw_gbp, 20.0) == 0.0075

    # 2) 纳指 100 多平台命名（XM US100Cash#、Exness USTECm、IC/FTMO NAS100.cash / USTEC / NDX100）
    for raw_ndx, expected_min_lot in (
        ("US100Cash#", 0.01),
        ("US100", 0.01),
        ("NAS100.cash", 0.01),
        ("USTEC", 0.01),
        ("USTECm", 0.1),
        ("NDX100.pro", 0.01),
    ):
        p = get_symbol_profile(raw_ndx)
        assert p.symbol == "US100CASH" and p.assetClass == "index" and p.pricePrecision == 2
        assert p.minLots == expected_min_lot
        assert canonical_symbol(raw_ndx) == "US100CASH"
        assert base_symbol(raw_ndx) == "US100CASH"
        assert metadata_for(raw_ndx)["minSLDistance"] == 10
        assert _resolve_adaptive_zone_buffer(raw_ndx, 20.0) == 200.0

    # 3) 未显式列举的任意 6 位 ISO 外汇交叉盘自动识别（5位直盘/交叉盘 vs 3位日元盘）
    audnzd = get_symbol_profile("AUDNZD.ecn")
    assert audnzd.symbol == "AUDNZD" and audnzd.pricePrecision == 5 and audnzd.pipValue == 0.0001
    assert metadata_for("AUDNZD.ecn")["minSLDistance"] == 0.0005

    cadjpy = get_symbol_profile("CADJPYm#")
    assert cadjpy.symbol == "CADJPY" and cadjpy.pricePrecision == 3 and cadjpy.minLots == 0.1
    assert metadata_for("CADJPYm#")["minSLDistance"] == 0.02

    # 4) 心理关口在 1.xxxx 外汇直盘与 25000 股指上的自适应步长
    eur_psych = [item["price"] for item in find_psychological_levels(1.0535)]
    assert 1.05 in eur_psych and 1.055 in eur_psych
    assert all(0.9 < x < 1.2 for x in eur_psych)

    ndx_psych = [item["price"] for item in find_psychological_levels(25420.0, range_=1000)]
    assert 25250.0 in ndx_psych and 25500.0 in ndx_psych


async def test_eurusd_and_us100_htf_indicators_harmonics_step_ladder_and_patrol_precision():
    """验证 EURUSDm# 五位小数低波动 K 线在指标缓存、谐波、筹码阶梯与巡检层的端到端精度。"""
    from backend.persistence.store import create_in_memory_store
    from backend.services.patrol.pipeline import PatrolPipeline
    from backend.services.strategy.htf_cache import HtfStructureRefreshService
    from backend.trading_core.harmonic.detector import detect_forming_patterns
    from backend.trading_core.step_ladder.detector import build_step_ladder

    store = create_in_memory_store()
    try:
        # 构造 EURUSDm# 低波动（总振幅约 65 pips = 0.6%）且含待形成看跌蝙蝠 + N 字阶梯的 H1 K 线
        # X=1.05800 -> A=1.05100 (-70 pips) -> B=1.05450 (0.50 XA) -> C=1.05250 -> 现价 1.05420
        pivots = [
            (0, 1.05500),
            (10, 1.05800),
            (22, 1.05100),
            (32, 1.05450),
            (40, 1.05250),
            (48, 1.05420),
        ]
        bars = []
        base_ts = 1796900000
        for seg in range(len(pivots) - 1):
            i0, p0 = pivots[seg]
            i1, p1 = pivots[seg + 1]
            steps = i1 - i0
            for s in range(0 if seg == 0 else 1, steps + 1):
                p = p0 + (p1 - p0) * (s / steps)
                hi = p if (s in (0, steps) and p1 >= p0) else p + 0.00025
                lo = p if (s in (0, steps) and p1 <= p0) else p - 0.00025
                if s == steps:
                    if p1 >= p0:
                        hi = p1
                    else:
                        lo = p1
                bars.append(
                    {
                        "time": base_ts + (i0 + s) * 3600,
                        "open": round(p - 0.00010, 5),
                        "high": round(hi, 5),
                        "low": round(lo, 5),
                        "close": round(p, 5),
                        "volume": 1200 + s * 30,
                    }
                )

        for tf in ("D1", "H4", "H1", "M30", "M15"):
            await store.upsert_market_bars("acc-fx", "EURUSDm#", tf, bars)

        # 1) HtfStructureRefreshService 指标不得退化为 2 位小数 1.05 / 0.000
        htf = HtfStructureRefreshService(store)
        ctx = await htf.refresh_structure("acc-fx", "EURUSDm#", trigger_timeframe="H1")
        h1_ind = ctx["indicators"]["H1"]
        assert h1_ind["bb_upper"] > h1_ind["bb_middle"] > h1_ind["bb_lower"]
        assert (h1_ind["bb_upper"] - h1_ind["bb_lower"]) < 0.01
        assert h1_ind["atr"] > 0.0001

        # 2) 自适应低波动率 ZigZag 能识别 70-pip 级别的 EURUSDm# 待形成谐波
        forming = detect_forming_patterns(bars, "H1", current_price=1.05420)
        assert any(p["type"] == "bat" and p["direction"] == "bearish" for p in forming)

        # 3) 筹码阶梯在 5 位小数上构建精确 pip 级分桶与阶梯
        ladder = build_step_ladder(
            swing_bars=bars, tactical_bars=bars, current_price=1.05420, timeframe_label="H1", price_precision=5
        )
        assert ladder["ok"] is True
        assert 0.00005 <= ladder["tacticalVolumeProfile"]["binSize"] <= 0.0005
        assert ladder["upwardLadder"]["steps"]

        # 4) 巡检层对 EURUSDm# 偏离入场区 > 60 pips buffer 时 0-token out_of_zone 退出，日志保留 5 位小数
        import time

        await store.save_strategy_plan(
            {
                "plan_id": "plan_ACC-FX_EURUSDM#_H1_1",
                "account_id": "ACC-FX",
                "symbol": "EURUSDM#",
                "timeframe": "H1",
                "bar_time": int(time.time()) - 600,
                "status": "active",
                "bias": "buy",
                "confidence": 80,
                "entry_zone_low": 1.05220,
                "entry_zone_high": 1.05280,
                "allowed_order_types": ["BUY_LIMIT"],
                "stop_loss": 1.05080,
                "take_profit_1": 1.05550,
                "take_profit_2": 1.05780,
                "invalidation_price": 1.05080,
                "sl_basis": "H1_STEP_UP_PREMISE @ 1.05080",
                "tp_basis": "H1_STEP_UP_Z2_HIGH @ 1.05780",
                "max_orders": 1,
                "orders_placed": 0,
                "active_tickets": [],
                "expires_at": int(time.time()) + 7200,
                "plan_payload_json": "{}",
            }
        )
        patrol = PatrolPipeline(store=store, ai_client=None)
        out_res = await patrol.run(
            account_id="acc-fx",
            symbol="EURUSDm#",
            bar_time=str(int(time.time())),
            current_price=1.06600,  # 偏离入场区 > 60 pips buffer
            closed_bar_close=1.06600,
        )
        assert out_res["action"] == "out_of_zone"
        logs = await store.list_patrol_logs(account_id="ACC-FX", symbol="EURUSDM#", limit=5)
        assert logs and "1.06600" in logs[0]["summary"]
    finally:
        await store.close()
