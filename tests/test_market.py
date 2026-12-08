"""行情计算与型号归一测试。"""
from app.market import compute_market, deal_pct, extract_model_key


def test_compute_market_basic():
    m = compute_market([2650, 2720, 2580, 2690, 2610, 2750])
    assert m["sufficient"]
    assert m["median"] == 2670
    assert m["count"] == 6
    assert m["p25"] < m["median"]
    assert m["min"] == 2580 and m["max"] == 2750


def test_compute_market_insufficient():
    m = compute_market([2600, 2700])
    assert not m["sufficient"]
    assert m["median"] is None
    assert deal_pct(2000, m) is None


def test_deal_pct():
    m = compute_market([2650, 2720, 2580, 2690, 2610, 2750])
    assert deal_pct(1980, m) == 25.8


def test_extract_model_camera():
    assert extract_model_key("相机", "个人自用 EOS R6 快门3万") == "eos-r6"
    assert extract_model_key("相机", "佳能 EOS R6 Mark II") == "eos-r6m2"
    assert extract_model_key("相机", "索尼 A7M4 机身") == "a7m4"
    assert extract_model_key("相机", "尼康 Z6II") == "z6ii"


def test_extract_model_phone_capacity():
    assert extract_model_key("手机", "iPhone 15 Pro 256G 国行") == "iphone15pro-256g"


def test_extract_model_fallback():
    assert extract_model_key("相机", "杂牌相机", fallback="相机") == "相机"
