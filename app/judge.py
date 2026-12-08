"""AI 判定：多供应商（OpenAI 兼容）自选、看图判定、额度管理与自动降级。

降级原则：key 为空 / 超额 / 接口报错 / JSON 解析失败 → 回退规则判定并标注原因，
监控不中断（原版解析失败直接判不推荐，本项目不丢商品）。
"""
from __future__ import annotations

import base64
import hashlib
import json
import re

import httpx

from .rules import Verdict, fuse_score, judge_by_rules, level_of, title_prescreen

SYSTEM_PROMPT = """你是闲鱼二手商品鉴别助手。根据商品图片、标题、描述、价格、行情参考与卖家信息，判断该商品是否符合买家需求。
重点识别风险：疑似翻新/维修（拆机痕迹、成色异常、批量同款、描述回避）、商家伪装个人（在售量大、话术模板化）、图片与描述不一致、价格异常低疑似骗局。
只输出 JSON，不要输出其他文字：
{"match": true或false, "confidence": 0到1的小数, "reasons": ["推荐理由"], "risks": ["风险点"], "seller_notes": "卖家画像一句话"}"""


class AIDegrade(Exception):
    """AI 不可用，需要降级规则判定。message 为降级原因。"""


def _download_image_b64(url: str, timeout: float = 10.0) -> str | None:
    try:
        resp = httpx.get(url, timeout=timeout, follow_redirects=True,
                         headers={"User-Agent": "Mozilla/5.0"})
        resp.raise_for_status()
        ctype = resp.headers.get("content-type", "image/jpeg").split(";")[0]
        if not ctype.startswith("image/"):
            ctype = "image/jpeg"
        b64 = base64.b64encode(resp.content).decode()
        return f"data:{ctype};base64,{b64}"
    except Exception:
        return None


def build_messages(task: dict, item: dict, market: dict | None,
                   image_urls: list[str], max_images: int = 3) -> tuple[list[dict], bool]:
    """构造 OpenAI 兼容 messages。返回 (messages, 是否带图)。"""
    market_text = ""
    if market and market.get("median"):
        market_text = (f"行情参考：同型号近30天中位价 ¥{market['median']:g}，"
                       f"P25 ¥{market.get('p25') or 0:g}，样本 {market.get('count', 0)} 个。")
    user_text = (
        f"买家需求：关键词「{task.get('keyword', '')}」，预算 ¥{task.get('min_price', 0):g}–¥{task.get('max_price', 0):g}"
        f"，好价线 ¥{task.get('bargain_line', 0):g}。规则：{task.get('rules_text', '')}\n"
        f"商品标题：{item.get('title', '')}\n"
        f"价格：¥{item.get('price', 0):g}。{market_text}\n"
        f"商品描述：{(item.get('description') or '（无描述）')[:1500]}\n"
        f"标签：{'、'.join(item.get('tags') or []) or '无'}；地区：{item.get('area', '')}\n"
        f"卖家：{item.get('seller_name', '')}，类型 {item.get('seller_type', '未知')}，"
        f"芝麻信用 {item.get('seller_credit', 0) or '未知'}，想要人数 {item.get('want_count', 0)}"
    )
    content: list[dict] = [{"type": "text", "text": user_text}]
    vision = False
    for url in (image_urls or [])[:max_images]:
        data_url = _download_image_b64(url)
        if data_url:
            content.append({"type": "image_url", "image_url": {"url": data_url}})
            vision = True
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": content},
    ]
    return messages, vision


def parse_ai_json(text: str) -> dict | None:
    if not text:
        return None
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
    except Exception:
        return None
    if not isinstance(data, dict) or "match" not in data:
        return None
    return {
        "match": bool(data.get("match")),
        "confidence": float(data.get("confidence") or 0),
        "reasons": [str(x) for x in (data.get("reasons") or [])],
        "risks": [str(x) for x in (data.get("risks") or [])],
        "seller_notes": str(data.get("seller_notes") or ""),
    }


def call_provider(provider: dict, messages: list[dict],
                  timeout: float = 30.0, retries: int = 2,
                  transport: httpx.BaseTransport | None = None) -> tuple[dict, dict]:
    """调用 OpenAI 兼容接口。返回 (ai_verdict, usage)。失败抛 AIDegrade。"""
    base = (provider.get("base_url") or "").rstrip("/")
    key = provider.get("api_key") or ""
    model = provider.get("model") or ""
    if not base or not model:
        raise AIDegrade("供应商未配置 base_url 或模型")
    if not key:
        raise AIDegrade("供应商未填 API key")
    last_err = ""
    for _ in range(retries + 1):
        try:
            with httpx.Client(timeout=timeout, transport=transport) as client:
                resp = client.post(
                    f"{base}/chat/completions",
                    headers={"Authorization": f"Bearer {key}",
                             "Content-Type": "application/json"},
                    json={"model": model, "messages": messages, "temperature": 0.2},
                )
            if resp.status_code != 200:
                last_err = f"接口返回 HTTP {resp.status_code}"
                continue
            data = resp.json()
            text = data["choices"][0]["message"]["content"]
            usage = data.get("usage") or {}
            verdict = parse_ai_json(text)
            if verdict is None:
                raise AIDegrade("AI 返回无法解析为结构化结论")
            return verdict, {
                "prompt_tokens": int(usage.get("prompt_tokens") or 0),
                "completion_tokens": int(usage.get("completion_tokens") or 0),
            }
        except AIDegrade:
            raise
        except Exception as exc:  # 网络/超时/格式
            last_err = f"{type(exc).__name__}: {exc}"
    raise AIDegrade(f"AI 接口调用失败（{last_err}）")


def check_quota(db, provider: dict, task: dict) -> str | None:
    """额度检查。返回 None 表示可调用，否则返回降级原因。"""
    p_usage = db.usage_today(provider_id=provider["id"])
    token_limit = int(provider.get("daily_token_limit") or 0)
    call_limit = int(provider.get("daily_call_limit") or 0)
    if token_limit and p_usage["total_tokens"] >= token_limit:
        return f"供应商「{provider.get('name')}」今日 token 已达上限 {token_limit}"
    if call_limit and p_usage["calls"] >= call_limit:
        return f"供应商「{provider.get('name')}」今日调用已达上限 {call_limit}"
    task_limit = int(task.get("ai_daily_limit") or 0)
    if task_limit:
        t_usage = db.usage_today(provider_id=provider["id"], task_id=task["id"])
        if t_usage["calls"] >= task_limit:
            return f"任务今日 AI 调用已达上限 {task_limit}"
    return None


def cache_key(task: dict, item: dict) -> str:
    """跨任务 AI 缓存键（super 零件）：商品内容 + 需求相关字段哈希。"""
    raw = json.dumps({
        "item_id": item.get("item_id"), "title": item.get("title"),
        "price": item.get("price"), "desc": (item.get("description") or "")[:500],
        "keyword": task.get("keyword"), "rules": task.get("rules_text"),
        "images": (item.get("images") or [])[:3],
    }, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()


def provider_chain(db, task: dict) -> list[dict]:
    """多供应商兜底链（super 零件）：任务指定 → 默认 → 其他启用供应商。"""
    chain: list[dict] = []
    seen: set[int] = set()
    if task.get("provider_id"):
        p = db.get_provider(int(task["provider_id"]))
        if p and p.get("enabled"):
            chain.append(p)
            seen.add(p["id"])
    default = db.default_provider()
    if default and default["id"] not in seen:
        chain.append(default)
        seen.add(default["id"])
    for p in db.list_providers(mask_key=False):
        if p.get("enabled") and p["id"] not in seen:
            chain.append(p)
            seen.add(p["id"])
    return chain


def judge_item(db, task: dict, item: dict, market: dict | None,
               seller_blacklist: list[str] | None = None,
               term_blacklist: list[str] | None = None,
               transport: httpx.BaseTransport | None = None) -> Verdict:
    """判定入口：AI 模式走预筛→缓存→供应商链，全部不可用才降级规则。"""
    feedback = db.seller_feedback(item.get("seller_name", ""))
    rule_verdict = judge_by_rules(task, item, market, seller_blacklist,
                                  term_blacklist, feedback)
    if task.get("decision_mode") != "ai":
        return rule_verdict
    if rule_verdict.hard_reject:
        rule_verdict.degrade_reason = "规则硬过滤已否决，未调用 AI"
        return rule_verdict
    if not title_prescreen(task, item):
        rule_verdict.degrade_reason = "AI 标题预筛未通过，按规则判定"
        return rule_verdict

    # 跨任务缓存：同商品同需求 24h 内只分析一次
    key = cache_key(task, item)
    cached = db.cache_get(key)
    ai = None
    provider_name = ""
    if cached:
        ai = cached
        provider_name = cached.get("_provider_name", "")
        rule_verdict.reasons.append("AI 结论来自跨任务缓存")
    else:
        chain = provider_chain(db, task)
        if not chain:
            rule_verdict.judge_mode = "rules_degraded"
            rule_verdict.degrade_reason = "未配置可用 AI 供应商"
            return rule_verdict
        image_urls = item.get("images") or ([item["image_url"]] if item.get("image_url") else [])
        messages, vision = build_messages(task, item, market, image_urls)
        errors: list[str] = []
        for provider in chain:
            quota_reason = check_quota(db, provider, task)
            if quota_reason:
                errors.append(quota_reason)
                continue
            try:
                ai, usage = call_provider(provider, messages, transport=transport)
            except AIDegrade as exc:
                errors.append(f"{provider.get('name')}：{exc}")
                continue
            db.record_usage(provider["id"], task["id"],
                            usage["prompt_tokens"], usage["completion_tokens"])
            provider_name = provider.get("name", "")
            ai["vision"] = vision
            db.cache_put(key, ai, provider_name)
            break
        if ai is None:
            rule_verdict.judge_mode = "rules_degraded"
            rule_verdict.degrade_reason = "；".join(errors) or "AI 供应商链全部不可用"
            return rule_verdict

    vision = bool(ai.get("vision"))
    v = Verdict(recommend=ai["match"], judge_mode="ai", vision=vision)
    v.ai_verdict = ai
    v.reasons = ai["reasons"] or rule_verdict.reasons
    v.risks = list(ai["risks"])
    image_urls = item.get("images") or ([item["image_url"]] if item.get("image_url") else [])
    if not vision and image_urls:
        v.risks.append("图片下载失败，已降级纯文本判定")
    if ai.get("seller_notes"):
        v.reasons.append("卖家画像：" + ai["seller_notes"])
    v.deal_pct = rule_verdict.deal_pct
    # 融合评分：规则分项 + AI 置信分
    sub = rule_verdict.subscores
    ai_s = ai["confidence"] * 100
    v.score, v.subscores = fuse_score(
        sub.get("价格", 50), sub.get("匹配", 50), sub.get("卖家", 50),
        ai_s, len(v.risks),
        10.0 if feedback.get("wrong", 0) >= 2 else 0.0,
    )
    v.level = level_of(v.score)
    if v.recommend and v.score < 45:
        v.recommend = False
        v.risks.append("融合评分低于 45，按不推处理")
    v.reasons.append(
        f"AI 置信度 {ai['confidence']:.0%}（{provider_name}），融合评分 {v.score:g}（{v.level}）"
    )
    return v
