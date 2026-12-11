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
