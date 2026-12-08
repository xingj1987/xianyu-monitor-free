"""解析层测试：接口 JSON、DOM 兜底、详情描述提取、风控识别。"""
import json
from pathlib import Path

from app import parsers

SAMPLES = Path(__file__).resolve().parent.parent / "samples"


def test_parse_search_json():
    payload = json.loads((SAMPLES / "sample_search.json").read_text(encoding="utf-8"))
    items = parsers.parse_search_json(payload)
    assert len(items) == 2
    assert items[0]["item_id"] == "7001"
    assert items[0]["price"] == 2250
    assert "验货宝" in items[0]["tags"]
    assert items[0]["seller_name"] == "自用出闲置"


def test_parse_search_json_ssr_empty():
    # SSR 改版后接口无 resultList → 空列表，触发 DOM 兜底
    assert parsers.parse_search_json({"data": {}}) == []


def test_parse_dom_html():
    html = (SAMPLES / "sample_dom.html").read_text(encoding="utf-8")
    items = parsers.parse_dom_html(html)
    assert len(items) == 2  # 重复卡片去重
    assert items[0]["price"] == 2250
    assert "验货宝" in items[0]["tags"]
    assert items[0]["source"] == "dom"


def test_parse_detail_description():
    payload = json.loads((SAMPLES / "sample_detail.json").read_text(encoding="utf-8"))
    detail = parsers.parse_detail_json(payload)
    assert "无拆无修" in detail["description"]
    assert detail["seller_credit"] == 780
    assert len(detail["images"]) == 2
    item = {"item_id": "7001", "title": "t", "description": "", "images": []}
    merged = parsers.merge_detail(item, detail)
    assert "发票齐全" in merged["description"]


def test_detect_risk_control():
    assert parsers.detect_risk_control('{"ret":["FAIL_SYS_USER_VALIDATE"]}')
    assert parsers.detect_risk_control("<div class=baxia-dialog>")
    assert not parsers.detect_risk_control('{"data":{}}')
