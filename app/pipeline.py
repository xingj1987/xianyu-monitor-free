"""任务管线：抓取结果 → 入库（含价格历史）→ 判定 → 通知（好价加急/常规汇总/降价重推）。"""
from __future__ import annotations

from datetime import datetime, timedelta

from . import market as market_mod
from .db import now_iso
from .judge import judge_item
from .notify import Notifier
from .rules import is_bargain
from .scraper import LoginRequiredError, RiskControlError, Scraper


def _blacklists(db, task: dict) -> tuple[list[str], list[str]]:
    """两级黑名单：全局（设置）+ 任务级（blacklist_text）。卖家名与词分开。"""
    sellers = [s.strip() for s in db.get_setting("seller_blacklist", "").splitlines() if s.strip()]
    terms = [s.strip() for s in db.get_setting("term_blacklist", "").splitlines() if s.strip()]
    for line in (task.get("blacklist_text") or "").splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("seller:"):
            sellers.append(line[len("seller:"):].strip())
        else:
            terms.append(line)
    return sellers, terms


def process_items(db, task: dict, items: list[dict],
                  notifier: Notifier | None = None,
                  transport=None) -> dict:
    """处理一批抓取到的商品。返回统计。样本管线与真实管线共用。"""
    notifier = notifier or Notifier(db, transport=transport)
    seller_blacklist, term_blacklist = _blacklists(db, task)
    stats = {"seen": 0, "new": 0, "recommended": 0, "urgent": 0, "digest": 0,
             "degraded": 0, "price_drops": 0, "blacklisted": 0, "deduped": 0}
    digest_entries: list[tuple[dict, object, int]] = []

    for item in items:
        stats["seen"] += 1
        item["category"] = task.get("category", "") or item.get("category", "")
        item["model_key"] = market_mod.extract_model_key(
            item["category"], item.get("title", ""),
            fallback=task.get("keyword", "") or "unknown",
        )
        prev = db.get_item(item["item_id"])
        prev_price = float(prev["last_price"]) if prev else None
        is_new = db.upsert_item(item)
        if is_new:
            stats["new"] += 1

        prices = db.price_history(item["category"], item["model_key"], days=30)
        market = market_mod.compute_market(prices)
        verdict = judge_item(db, task, item, market, seller_blacklist,
                             term_blacklist, transport=transport)
        if verdict.judge_mode == "rules_degraded":
            stats["degraded"] += 1
        if any("黑名单" in r for r in verdict.risks):
            stats["blacklisted"] += 1
        result_id = db.add_result(task["id"], item["item_id"], verdict.to_dict())

        if not verdict.recommend:
            continue
        stats["recommended"] += 1

        # 通知决策：好价加急；跨任务去重（24h 内同商品同价只推一次，super 零件）；
        # 已通知过的商品仅在降价跨线/降幅≥10% 时再推
        price = float(item.get("price") or 0)
        bargain = is_bargain(task, item, verdict)
        if db.was_notified(item["item_id"], price):
            stats["deduped"] += 1
            continue
        last_notified = db.last_notified_price(task["id"], item["item_id"])
        if last_notified is not None:
            dropped = price < last_notified and (
                bargain or (last_notified - price) / last_notified >= 0.10
            )
            if not dropped:
                continue
            stats["price_drops"] += 1
            verdict.reasons.insert(
                0, f"降价提醒：¥{last_notified:g} → ¥{price:g}"
            )
        if bargain:
            notifier.notify_bargain(task, item, verdict)
            db.mark_notified(result_id, "urgent")
            db.mark_item_notified(item["item_id"], price)
            stats["urgent"] += 1
        else:
            digest_entries.append((item, verdict, result_id))

    if digest_entries:
        pairs = [(i, v) for i, v, _ in digest_entries]
        notifier.notify_digest(task, pairs)
        for item, _, rid in digest_entries:
            db.mark_notified(rid, "digest")
            db.mark_item_notified(item["item_id"], float(item.get("price") or 0))
        stats["digest"] = len(digest_entries)
    return stats


async def run_task(db, task: dict, state_path: str,
                   notifier: Notifier | None = None) -> dict:
    """真实运行一个任务（含风控真停、失败守卫、自适应降频的运行时状态更新）。"""
    notifier = notifier or Notifier(db)
    task_id = task["id"]
    db.set_task_runtime(task_id, last_run_at=now_iso())
    db.log(task_id, f"任务「{task.get('name')}」开始运行")
    scraper = Scraper(state_path, log=lambda m: db.log(task_id, m))
    seller_blacklist, _ = _blacklists(db, task)
    try:
        items = await scraper.scrape_task(task, seller_blacklist=seller_blacklist)
    except RiskControlError as exc:
        cooldown = (datetime.now().astimezone() + timedelta(hours=6)).isoformat(timespec="seconds")
        db.set_task_runtime(task_id, state="cooldown", cooldown_until=cooldown,
                            fail_count=int(task.get("fail_count") or 0) + 1)
        db.log(task_id, f"触发闲鱼风控（{exc}），任务冷却 6 小时", "error")
        notifier.notify_system(
            "触发闲鱼风控",
            f"任务「{task.get('name')}」触发风控验证（{exc}），已自动停跑 6 小时。"
            "请在 Chrome 里正常打开闲鱼完成验证，必要时重新导出登录态。",
        )
        return {"ok": False, "reason": "risk_control"}
    except LoginRequiredError as exc:
        db.set_task_runtime(task_id, state="paused",
                            fail_count=int(task.get("fail_count") or 0) + 1)
        db.log(task_id, f"登录态失效：{exc}", "error")
        notifier.notify_system(
            "登录态失效",
            f"任务「{task.get('name')}」因登录态失效暂停：{exc}。"
            "请用扩展重新导出 xianyu_state.json 并在后台导入。",
        )
        return {"ok": False, "reason": "login_required"}
    except Exception as exc:
        fails = int(task.get("fail_count") or 0) + 1
        state = "paused" if fails >= 3 else "active"
        db.set_task_runtime(task_id, fail_count=fails, state=state)
        db.log(task_id, f"运行失败（第 {fails} 次）：{type(exc).__name__}: {exc}", "error")
        if fails >= 3:
            notifier.notify_system(
                "任务连续失败已暂停",
                f"任务「{task.get('name')}」连续失败 3 次，已暂停，请到后台查看日志。",
            )
        return {"ok": False, "reason": "error"}

    stats = process_items(db, task, items, notifier)
    # 接口健康自检：整轮 0 商品且接口/DOM 双路皆空 → 疑似接口改版，告警
    if stats["seen"] == 0 and getattr(scraper, "last_health", {}).get("suspect_broken"):
        db.log(task_id, "健康自检：搜索接口与 DOM 双路均无数据，疑似闲鱼接口改版", "warn")
        if int(task.get("empty_streak") or 0) >= 2:
            notifier.notify_system(
                "抓取疑似失效",
                f"任务「{task.get('name')}」连续多轮抓到 0 件商品且接口/DOM 双路皆空，"
                "可能是闲鱼搜索页改版，请到后台查看日志。",
            )
    # 自适应降频：连续空结果拉长间隔（由调度器读取 empty_streak）
    empty_streak = int(task.get("empty_streak") or 0)
    if stats["new"] == 0:
        empty_streak += 1
    else:
        empty_streak = 0
    db.set_task_runtime(task_id, fail_count=0, empty_streak=empty_streak, state="active")
    db.log(
        task_id,
        f"运行完成：看到 {stats['seen']} 件，新 {stats['new']} 件，推荐 {stats['recommended']} 件，"
        f"好价加急 {stats['urgent']}，汇总 {stats['digest']}，降价重推 {stats['price_drops']}，"
        f"AI 降级 {stats['degraded']}",
    )
    return {"ok": True, "stats": stats}
