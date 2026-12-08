"""规则引擎测试：排除词、AND/OR、词边界、卖家过滤、好价判定。"""
from app.rules import is_bargain, judge_by_rules, parse_rules, term_matches

TASK = {
    "name": "EOS R6", "mode": "watch", "keyword": "EOS R6",
    "min_price": 1500, "max_price": 2600, "bargain_line": 2400,
    "deal_threshold_pct": 15,
    "rules_text": "+r6\n(快门|盒说全)\n-进水\n-维修\n*无拆\n*验货宝",
    "personal_only": 1, "min_credit": 0,
}


def _item(**kw):
    base = {"item_id": "1", "title": "EOS R6 自用 快门3万", "price": 2300,
            "description": "无拆无修", "tags": ["验货宝"],
            "seller_name": "卖家A", "seller_type": "personal", "seller_credit": 780}
    base.update(kw)
    return base


def test_parse_rules_groups():
    rs = parse_rules(TASK["rules_text"])
    assert rs.must == ["r6"]
    assert rs.any_groups == [["快门", "盒说全"]]
    assert rs.exclude == ["进水", "维修"]
    assert rs.good == ["无拆", "验货宝"]


def test_term_boundary():
    text = "佳能 eos r6 快门3万 机身"
    assert term_matches("快门", text)
    assert term_matches("r6", "eos r6 快门")
    assert not term_matches("r6", "eosr6x")


def test_exclude_word_rejects():
    v = judge_by_rules(TASK, _item(title="EOS R6 进水维修机", description="进水"))
    assert not v.recommend
    assert any("排除词" in r for r in v.risks)


def test_exclude_in_description_only():
    # 描述是原版抓不到的——本项目描述参与判定
    v = judge_by_rules(TASK, _item(title="EOS R6 成色好", description="换过快门组维修过"))
    assert not v.recommend


def test_missing_must_rejects():
    v = judge_by_rules(TASK, _item(title="佳能 EOS RP 全新", description="未拆封"))
    assert not v.recommend


def test_recommend_and_bargain():
    v = judge_by_rules(TASK, _item(price=2250))
    assert v.recommend
    assert is_bargain(TASK, _item(price=2250), v)


def test_price_floor_blocks_scam():
    v = judge_by_rules(TASK, _item(price=800))
    assert not v.recommend
    assert any("下限" in r for r in v.risks)


def test_merchant_filtered():
    v = judge_by_rules(TASK, _item(seller_type="merchant"))
    assert not v.recommend


def test_blacklist_blocks():
    v = judge_by_rules(TASK, _item(), seller_blacklist=["卖家A"])
    assert not v.recommend


def test_market_deal_pct():
    market = {"median": 2650, "p25": 2600, "p10": 2550, "count": 6, "sufficient": True}
    v = judge_by_rules(TASK, _item(price=1980), market)
    assert v.recommend
    assert v.deal_pct == 25.3
    assert is_bargain(TASK, _item(price=1980), v)


def test_scan_mode_requires_deal():
    task = dict(TASK, mode="scan", bargain_line=0)
    market = {"median": 2650, "p25": 2600, "p10": 2550, "count": 6, "sufficient": True}
    v = judge_by_rules(task, _item(price=2590), market)
    assert not v.recommend  # 仅低于行情 2.3%，宽扫不推
    v2 = judge_by_rules(task, _item(price=2100), market)
    assert v2.recommend
