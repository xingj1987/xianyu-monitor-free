"""AI 判定测试：mock 接口验证看图结构、额度降级、多供应商兜底、跨任务缓存。"""
import json

import httpx
import pytest

from app.db import DB
from app.judge import judge_item

AI_JSON = {"match": True, "confidence": 0.9, "reasons": ["成色好、无矿迹象"],
           "risks": [], "seller_notes": "个人卖家，评价正常"}


def _transport_ok(calls: list):
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.content))
        return httpx.Response(200, json={
            "choices": [{"message": {"content": json.dumps(AI_JSON, ensure_ascii=False)}}],
            "usage": {"prompt_tokens": 1200, "completion_tokens": 80},
        })
    return httpx.MockTransport(handler)


def _transport_fail():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": "boom"})
    return httpx.MockTransport(handler)


@pytest.fixture()
def db(tmp_path):
    return DB(tmp_path / "test.db")


@pytest.fixture()
def task(db):
    tid = db.create_task({
        "name": "AI任务", "mode": "watch", "keyword": "EOS R6",
        "category": "相机", "min_price": 1500, "max_price": 2600,
        "bargain_line": 2400, "rules_text": "+r6\n-进水",
        "personal_only": 1, "decision_mode": "ai", "ai_daily_limit": 200,
    })
    return db.get_task(tid)


ITEM = {"item_id": "1001", "title": "个人自用 EOS R6 快门3万", "price": 2250,
        "description": "无矿在保", "tags": ["验货宝"], "seller_name": "自用出闲置",
        "seller_type": "personal", "seller_credit": 780, "images": [], "image_url": ""}


def test_ai_judge_ok(db, task):
    db.create_provider({"name": "测试供应商", "base_url": "https://api.example.com/v1",
                        "api_key": "sk-test", "model": "test-vision", "is_default": 1})
    calls = []
    v = judge_item(db, task, dict(ITEM), None, transport=_transport_ok(calls))
    assert v.judge_mode == "ai"
    assert v.recommend
    assert v.ai_verdict["confidence"] == 0.9
    assert v.score >= 45
    usage = db.usage_today()
    assert usage["calls"] == 1 and usage["total_tokens"] == 1280


def test_ai_cache_cross_task(db, task):
    db.create_provider({"name": "测试供应商", "base_url": "https://api.example.com/v1",
                        "api_key": "sk-test", "model": "test-vision", "is_default": 1})
    calls = []
    judge_item(db, task, dict(ITEM), None, transport=_transport_ok(calls))
    v2 = judge_item(db, task, dict(ITEM), None, transport=_transport_ok(calls))
    assert len(calls) == 1  # 第二次命中缓存，未再调用
    assert v2.judge_mode == "ai"


def test_ai_quota_degrade(db, task):
    db.create_provider({"name": "限额供应商", "base_url": "https://api.example.com/v1",
                        "api_key": "sk-test", "model": "m", "is_default": 1,
                        "daily_call_limit": 1})
    calls = []
    judge_item(db, task, dict(ITEM), None, transport=_transport_ok(calls))
    other = dict(ITEM, item_id="1002", title="EOS R6 另一件")
    v = judge_item(db, task, other, None, transport=_transport_ok(calls))
    assert v.judge_mode == "rules_degraded"
    assert "上限" in v.degrade_reason
    assert v.recommend  # 降级规则仍能推荐，监控不中断


def test_provider_fallback_chain(db, task):
    db.create_provider({"name": "坏供应商", "base_url": "https://bad.example.com/v1",
                        "api_key": "sk-bad", "model": "m", "is_default": 1})
    db.create_provider({"name": "好供应商", "base_url": "https://api.example.com/v1",
                        "api_key": "sk-test", "model": "test-vision"})

    def handler(request: httpx.Request) -> httpx.Response:
        if "bad.example.com" in str(request.url):
            return httpx.Response(500, json={"error": "boom"})
        return httpx.Response(200, json={
            "choices": [{"message": {"content": json.dumps(AI_JSON, ensure_ascii=False)}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 10},
        })

    v = judge_item(db, task, dict(ITEM), None, transport=httpx.MockTransport(handler))
    assert v.judge_mode == "ai"
    assert "好供应商" in "；".join(v.reasons)


def test_no_provider_degrade(db, task):
    v = judge_item(db, task, dict(ITEM), None, transport=_transport_fail())
    assert v.judge_mode == "rules_degraded"
    assert "未配置" in v.degrade_reason


def test_hard_reject_skips_ai(db, task):
    db.create_provider({"name": "测试供应商", "base_url": "https://api.example.com/v1",
                        "api_key": "sk-test", "model": "m", "is_default": 1})
    calls = []
    bad = dict(ITEM, title="EOS R6 进水维修机", description="进水批量出")
    v = judge_item(db, task, bad, None, transport=_transport_ok(calls))
    assert not v.recommend
    assert calls == []  # 硬过滤否决，不浪费 AI 额度
