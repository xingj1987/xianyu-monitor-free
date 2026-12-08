"""规则引擎 + 融合评分。

规则：AND 必备 / OR 任一 / 排除词 / 好信号（语法见 parse_rules）。
评分：QB 式三维加权融合（价格分/匹配分/卖家分，AI 模式加 AI 置信分），
0–100 分 + 分项 + 风险惩罚（每风险 -5、上限 -20）+ 四档等级。
匹配：纯英数字词按词边界（16g 命中「16G显存」不命中「16gb」）；含中文按子串。
匹配文本 = 标题 + 描述全文 + 标签 + 卖家昵称（描述为本项目相对三方的增量）。
黑名单：卖家名精确匹配 + 词匹配，支持 re: 正则前缀（super 两级黑名单形态）。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

_ALNUM_RE = re.compile(r"^[a-z0-9][a-z0-9 .+\-]*$")

LEVELS = [(75, "强推"), (60, "可入"), (45, "观望"), (0, "不推")]


def level_of(score: float) -> str:
    for threshold, name in LEVELS:
        if score >= threshold:
            return name
    return "不推"


def normalize_text(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").lower()).strip()


def term_matches(term: str, text: str) -> bool:
    term = normalize_text(term)
    if not term:
        return False
    if _ALNUM_RE.match(term):
        pattern = r"(?<![a-z0-9])" + re.escape(term) + r"(?![a-z0-9])"
        return re.search(pattern, text) is not None
    return term in text


def blacklist_hit(item: dict, seller_blacklist: list[str],
                  term_blacklist: list[str]) -> str | None:
    """两级黑名单拦截判定。命中返回原因，否则 None。词支持 re: 正则。"""
    seller = item.get("seller_name", "")
    if seller and seller in seller_blacklist:
        return f"卖家黑名单：{seller}"
    text = build_match_text(item)
    for term in term_blacklist:
        term = term.strip()
        if not term:
            continue
        if term.startswith("re:"):
            try:
                if re.search(term[3:], text, re.I):
                    return f"黑名单正则命中：{term}"
            except re.error:
                continue
        elif term_matches(term, text):
            return f"黑名单词命中：「{term}」"
    return None


@dataclass
class RuleSet:
    must: list[str] = field(default_factory=list)
    any_groups: list[list[str]] = field(default_factory=list)
    exclude: list[str] = field(default_factory=list)
    good: list[str] = field(default_factory=list)


def parse_rules(rules_text: str) -> RuleSet:
    rs = RuleSet()
    default_group: list[str] = []
    for raw_line in (rules_text or "").replace(",", "\n").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        tokens = re.findall(r"\([^)]*\)|\S+", line)
        for tok in tokens:
            if tok.startswith("(") and tok.endswith(")"):
                group = [t.strip() for t in tok[1:-1].split("|") if t.strip()]
                if group:
                    rs.any_groups.append(group)
            elif tok.startswith("+"):
                rs.must.append(tok[1:])
            elif tok.startswith("-"):
                rs.exclude.append(tok[1:])
            elif tok.startswith("*"):
                rs.good.append(tok[1:])
            else:
                default_group.append(tok)
    if default_group:
        rs.any_groups.append(default_group)
    rs.must = list(dict.fromkeys(rs.must))
    rs.exclude = list(dict.fromkeys(rs.exclude))
    rs.good = list(dict.fromkeys(rs.good))
    rs.any_groups = [list(dict.fromkeys(g)) for g in rs.any_groups]
    return rs


@dataclass
class Verdict:
    recommend: bool
    score: float = 0.0
    level: str = "不推"
    subscores: dict = field(default_factory=dict)
    reasons: list[str] = field(default_factory=list)
    risks: list[str] = field(default_factory=list)
    judge_mode: str = "rules"
    deal_pct: float | None = None
    ai_verdict: dict | None = None
    vision: bool = False
    degrade_reason: str = ""
    hard_reject: bool = False

    def to_dict(self) -> dict:
        return {
            "recommend": self.recommend,
            "score": self.score,
            "level": self.level,
            "subscores": self.subscores,
            "reasons": self.reasons,
            "risks": self.risks,
            "judge_mode": self.judge_mode,
            "deal_pct": self.deal_pct,
            "ai_verdict": self.ai_verdict,
            "vision": self.vision,
            "degrade_reason": self.degrade_reason,
        }


def build_match_text(item: dict) -> str:
    parts = [
        item.get("title", ""),
        item.get("description", ""),
        " ".join(item.get("tags") or []),
        item.get("seller_name", ""),
        item.get("area", ""),
    ]
    return normalize_text(" ".join(parts))


def _price_score(task: dict, price: float, deal_pct: float | None) -> float:
    if deal_pct is not None:
        # 低于行情 30%→100，15%→75，0%→50，高于行情线性降
        return max(0.0, min(100.0, 50 + deal_pct * 1.67))
    bargain_line = float(task.get("bargain_line") or 0)
    max_price = float(task.get("max_price") or 0)
    if bargain_line and price <= bargain_line:
        return 80.0
    if max_price and price > 0:
        return max(20.0, 70.0 - (price / max_price) * 20)
    return 50.0


def _seller_score(item: dict) -> float:
    score = 0.0
    if item.get("seller_type") == "personal":
        score += 40
    credit = int(item.get("seller_credit") or 0)
    if credit >= 750:
        score += 40
    elif credit >= 700:
        score += 30
    elif credit >= 650:
        score += 20
    elif credit > 0:
        score += 10
    if "验货宝" in (item.get("tags") or []):
        score += 20
    return min(100.0, score)


def fuse_score(price_s: float, match_s: float, seller_s: float,
               ai_s: float | None, risk_count: int,
               feedback_penalty: float = 0.0) -> tuple[float, dict]:
    """三维（AI 模式四维）加权融合。返回 (总分, 分项)。"""
    if ai_s is None:
        total = price_s * 0.40 + match_s * 0.35 + seller_s * 0.25
        sub = {"价格": round(price_s, 1), "匹配": round(match_s, 1),
               "卖家": round(seller_s, 1)}
    else:
        total = price_s * 0.30 + match_s * 0.20 + seller_s * 0.20 + ai_s * 0.30
        sub = {"价格": round(price_s, 1), "匹配": round(match_s, 1),
               "卖家": round(seller_s, 1), "AI": round(ai_s, 1)}
    penalty = min(20.0, risk_count * 5.0) + feedback_penalty
    total = max(0.0, min(100.0, total - penalty))
    if penalty:
        sub["风险惩罚"] = -round(penalty, 1)
    return round(total, 1), sub


def judge_by_rules(task: dict, item: dict, market: dict | None = None,
                   seller_blacklist: list[str] | None = None,
                   term_blacklist: list[str] | None = None,
                   seller_feedback: dict | None = None) -> Verdict:
    v = Verdict(recommend=False)
    price = float(item.get("price") or 0)

    # 黑名单拦截（两级：全局 + 任务级，调用方合并后传入）
    hit = blacklist_hit(item, seller_blacklist or [], term_blacklist or [])
    if hit:
        v.risks.append(hit)
        v.hard_reject = True
        return v

    min_price = float(task.get("min_price") or 0)
    max_price = float(task.get("max_price") or 0)
    if price <= 0:
        v.risks.append("价格异常")
        v.hard_reject = True
        return v
    if min_price and price < min_price:
        v.risks.append(f"低于价格下限 {min_price:g}（防骗过滤）")
        v.hard_reject = True
        return v
    if max_price and price > max_price:
        v.risks.append(f"高于预算上限 {max_price:g}")
        v.hard_reject = True
        return v

    if task.get("personal_only") and item.get("seller_type") == "merchant":
        v.risks.append("商家卖家（任务只看个人闲置）")
        v.hard_reject = True
        return v
    min_credit = int(task.get("min_credit") or 0)
    credit = int(item.get("seller_credit") or 0)
    if min_credit and credit and credit < min_credit:
        v.risks.append(f"芝麻信用 {credit} 低于门槛 {min_credit}")
        v.hard_reject = True
        return v

    # 站点标签硬要求（如验货宝）
    require_tags = [t.strip() for t in (task.get("require_tags") or "").split(",") if t.strip()]
    item_tags = item.get("tags") or []
    missing_tags = [t for t in require_tags if t not in item_tags]
    if missing_tags:
        v.risks.append("缺少必备标签：" + "、".join(missing_tags))
        v.hard_reject = True
        return v

    text = build_match_text(item)
    rs = parse_rules(task.get("rules_text", ""))

    for term in rs.exclude:
        if term_matches(term, text):
            v.risks.append(f"命中排除词「{term}」")
            v.hard_reject = True
            return v

    missing = [t for t in rs.must if not term_matches(t, text)]
    if missing:
        v.risks.append("缺少必备词：" + "、".join(missing))
        v.hard_reject = True
        return v

    match_s = 0.0
    if rs.must:
        v.reasons.append("必备词全中：" + "、".join(rs.must))
        match_s += 40
    for group in rs.any_groups:
        hit_terms = [t for t in group if term_matches(t, text)]
        if not hit_terms:
            v.risks.append("未命中任一词组（" + "|".join(group) + "）")
            v.hard_reject = True
            return v
        v.reasons.append("命中：" + "、".join(hit_terms))
        match_s += 30
    good_hits = [t for t in rs.good if term_matches(t, text)]
    if good_hits:
        v.reasons.append("好信号：" + "、".join(good_hits))
        match_s += min(30, 10 * len(good_hits))
    match_s = min(100.0, match_s) if (rs.must or rs.any_groups or rs.good) else 50.0

    bargain_line = float(task.get("bargain_line") or 0)
    threshold = float(task.get("deal_threshold_pct") or 15)
    if market and market.get("median"):
        median = market["median"]
        deal = (median - price) / median * 100
        v.deal_pct = round(deal, 1)
        v.reasons.append(
            f"行情中位 ¥{median:g}（{market.get('count', 0)} 个样本），低于行情 {deal:.1f}%"
        )
        if deal >= threshold:
            v.reasons.append(f"达到好价阈值（≥{threshold:g}%）")
    if bargain_line and price <= bargain_line:
        v.reasons.append(f"命中好价线 ¥{bargain_line:g}")

    # 反馈闭环：该卖家被多次标错 → 惩罚
    feedback_penalty = 0.0
    if seller_feedback and seller_feedback.get("wrong", 0) >= 2:
        feedback_penalty = 10.0
        v.risks.append(f"该卖家有 {seller_feedback['wrong']} 次被标「判错了」")

    price_s = _price_score(task, price, v.deal_pct)
    seller_s = _seller_score(item)
    v.score, v.subscores = fuse_score(price_s, match_s, seller_s, None,
                                      len(v.risks), feedback_penalty)
    v.level = level_of(v.score)

    if task.get("mode") == "scan":
        is_deal = (v.deal_pct is not None and v.deal_pct >= threshold) or (
            bargain_line and price <= bargain_line
        )
        v.recommend = bool(is_deal) and v.score >= 45
        if not is_deal:
            v.risks.append("未达到好价标准（宽扫模式只推好价）")
    else:
        v.recommend = v.score >= 45
    return v


def title_prescreen(task: dict, item: dict) -> bool:
    """AI 标题预筛（super 零件）：标题明显不符合需求时跳过 AI 调用。
    返回 True 表示通过预筛（可调 AI）。预筛异常时 fail-open 返回 True。"""
    try:
        title = normalize_text(item.get("title", ""))
        rs = parse_rules(task.get("rules_text", ""))
        for term in rs.exclude:
            if term_matches(term, title):
                return False
        for term in rs.must:
            if not term_matches(term, title):
                # 必备词可能只出现在描述里，标题缺失不直接否决 AI，
                # 仅当标题与关键词完全无关时跳过
                keyword = normalize_text(task.get("keyword", ""))
                first_kw = keyword.split(" ")[0] if keyword else ""
                if first_kw and first_kw not in title and not term_matches(first_kw, title):
                    return False
                return True
        return True
    except Exception:
        return True


def is_bargain(task: dict, item: dict, verdict: Verdict) -> bool:
    price = float(item.get("price") or 0)
    bargain_line = float(task.get("bargain_line") or 0)
    if bargain_line and price <= bargain_line:
        return True
    threshold = float(task.get("deal_threshold_pct") or 15)
    return verdict.deal_pct is not None and verdict.deal_pct >= threshold
