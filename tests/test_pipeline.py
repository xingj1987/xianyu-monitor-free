"""管线测试：样本数据判定、好价加急、降价重推、黑名单拦截、跨任务去重、抄底榜。"""
import json
from pathlib import Path

import httpx
import pytest

from app import pipeline
from app.db import DB
from app.market import find_dips
from app.notify import Notifier

SAMPLES = Path(__file__).resolve().parent.parent / "samples"


class FakeNotifier(Notifier):
    def __init__(self, db):
        super().__init__(db)
        self.bargains = []
        self.digests = []

    def notify_bargain(self, task, item, verdict):
        self.bargains.append(item["item_id"])
        return True

    def notify_digest(self, task, entries):
        self.digests.append([i["item_id"] for i, _ in entries])
        return True


@pytest.fixture()
def db(tmp_path):
    return DB(tmp_path / "test.db")


@pytest.fixture()
def task(db):
    tid = db.create_task({
        "name": "EOS R6", "mode": "watch", "keyword": "EOS R6",
        "category": "相机", "min_price": 1500, "max_price": 2600,
        "bargain_line": 2400,
        "rules_text": "+r6\n-进水\n-维修\n*快门\n*验货宝",
        "personal_only": 1,
    })
    return db.get_task(tid)


def _samples():
    return json.loads((SAMPLES / "sample_items.json").read_text(encoding="utf-8"))


def test_pipeline_sample(db, task):
    data = _samples()
    for obs in data["history"]:
        db.upsert_item(obs)
    notifier = FakeNotifier(db)
    stats = pipeline.process_items(db, task, data["items"], notifier)
    assert stats["seen"] == 6
    # 推荐：1001（2250 好价）、1005（1980 好价）、1006（2590 常规）
    assert stats["recommended"] == 3
    assert set(notifier.bargains) == {"1001", "1005"}
    assert stats["digest"] == 1
    # 进水 1002、维修 1003、非 R6 1004 被否
    results = {r["item_id"]: r for r in db.list_results(task_id=task["id"])}
    assert results["1002"]["verdict"] == "reject"
    assert results["1003"]["verdict"] == "reject"
    assert results["1004"]["verdict"] == "reject"
    # 融合评分与等级落库
    assert results["1005"]["score"] >= 60
    assert results["1005"]["level"] in ("强推", "可入")


def test_price_drop_repush(db, task):
    data = _samples()
    for obs in data["history"]:
        db.upsert_item(obs)
    notifier = FakeNotifier(db)
    item = dict(data["items"][0])  # 1001 @2250
    pipeline.process_items(db, task, [item], notifier)
    assert notifier.bargains == ["1001"]
    # 同价再跑：跨任务去重，不重复推
    pipeline.process_items(db, task, [dict(item)], notifier)
    assert notifier.bargains == ["1001"]
    # 降价到 1900：重新推送
    dropped = dict(item, price=1900)
    stats = pipeline.process_items(db, task, [dropped], notifier)
    assert notifier.bargains == ["1001", "1001"]
    assert stats["price_drops"] == 1


def test_blacklist_intercept(db, task):
    db.set_setting("seller_blacklist", "自用出闲置")
    data = _samples()
    notifier = FakeNotifier(db)
    stats = pipeline.process_items(db, task, [data["items"][0]], notifier)
    assert stats["blacklisted"] == 1
    assert stats["recommended"] == 0
    assert notifier.bargains == []


def test_task_blacklist_regex(db, task):
    db.update_task(task["id"], {"blacklist_text": "re:急出|清仓"})
    task = db.get_task(task["id"])
    data = _samples()
    notifier = FakeNotifier(db)
    stats = pipeline.process_items(db, task, [data["items"][4]], notifier)  # 1005 急出
    assert stats["blacklisted"] == 1


def test_find_dips():
    series = {
        "a": [{"price": 3000}, {"price": 2800}, {"price": 2600}],   # 跌 13.3%
        "b": [{"price": 3000}, {"price": 2900}, {"price": 2950}],   # 非严格递减
        "c": [{"price": 2000}, {"price": 1950}, {"price": 1900}],   # 跌 5%
    }
    dips = find_dips(series)
    assert [d["item_id"] for d in dips] == ["a"]
    assert dips[0]["drop_pct"] == 13.3
