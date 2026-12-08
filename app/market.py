"""价格历史与行情计算：中位数 / 分位数 / 低于行情幅度；型号归一。"""
from __future__ import annotations

import re
import statistics

# 品类型号词典：从标题提取 model_key 的正则（按顺序匹配，命中即返回）
MODEL_PATTERNS: dict[str, list[tuple[str, str]]] = {
    "相机": [
        (r"eos\s*r6\s*(mark\s*ii|二代|2)", "eos-r6m2"),
        (r"eos\s*r6", "eos-r6"),
        (r"eos\s*r5", "eos-r5"),
        (r"eos\s*rp", "eos-rp"),
        (r"a7\s*(m4|iv)", "a7m4"),
        (r"a7\s*c", "a7c"),
        (r"z6\s*ii", "z6ii"),
        (r"z6", "z6"),
        (r"x-?t5", "xt5"),
        (r"x100v", "x100v"),
    ],
    "手机": [
        (r"iphone\s*16\s*pro\s*max", "iphone16promax"),
        (r"iphone\s*16\s*pro", "iphone16pro"),
        (r"iphone\s*16", "iphone16"),
        (r"iphone\s*15\s*pro\s*max", "iphone15promax"),
        (r"iphone\s*15\s*pro", "iphone15pro"),
        (r"iphone\s*15", "iphone15"),
        (r"iphone\s*14\s*pro", "iphone14pro"),
        (r"iphone\s*14", "iphone14"),
        (r"iphone\s*13", "iphone13"),
        (r"小米\s*15\s*pro", "xiaomi15pro"),
        (r"小米\s*15", "xiaomi15"),
        (r"小米\s*14", "xiaomi14"),
    ],
}


def extract_model_key(category: str, title: str, fallback: str = "") -> str:
    text = (title or "").lower()
    for pattern, key in MODEL_PATTERNS.get(category, []):
        if re.search(pattern, text):
            # 手机补存储容量区分行情
            if category == "手机":
                m = re.search(r"(128|256|512)\s*g|1\s*tb?", text)
                if m:
                    cap = m.group(0).replace(" ", "")
                    return f"{key}-{cap}"
            return key
    return fallback or "unknown"


def _percentile(sorted_prices: list[float], pct: float) -> float:
    if not sorted_prices:
        return 0.0
    if len(sorted_prices) == 1:
        return sorted_prices[0]
    rank = (len(sorted_prices) - 1) * pct
    low = int(rank)
    high = min(low + 1, len(sorted_prices) - 1)
    frac = rank - low
    return sorted_prices[low] * (1 - frac) + sorted_prices[high] * frac


def compute_market(prices: list[float], min_samples: int = 5) -> dict:
    """由历史观测价计算行情。样本不足时 median 为 None（判定回退好价线）。"""
    clean = sorted(p for p in prices if p and p > 0)
    result = {"count": len(clean), "median": None, "p25": None, "p10": None,
              "min": None, "max": None, "sufficient": False}
    if not clean:
        return result
    result["min"] = clean[0]
    result["max"] = clean[-1]
    if len(clean) >= min_samples:
        result["median"] = round(statistics.median(clean), 2)
        result["p25"] = round(_percentile(clean, 0.25), 2)
        result["p10"] = round(_percentile(clean, 0.10), 2)
        result["sufficient"] = True
    return result


def deal_pct(price: float, market: dict) -> float | None:
    if not market or not market.get("median") or price <= 0:
        return None
    return round((market["median"] - price) / market["median"] * 100, 1)


def find_dips(series_by_item: dict[str, list[dict]], min_drop_pct: float = 10.0,
              tail: int = 3) -> list[dict]:
    """抄底榜（super 零件）：末 tail 次观测严格递减且累计跌幅 ≥ min_drop_pct。"""
    dips = []
    for item_id, series in series_by_item.items():
        prices = [float(s["price"]) for s in series if float(s["price"]) > 0]
        if len(prices) < tail:
            continue
        window = prices[-tail:]
        if not all(window[i] > window[i + 1] for i in range(len(window) - 1)):
            continue
        drop = (window[0] - window[-1]) / window[0] * 100
        if drop >= min_drop_pct:
            dips.append({
                "item_id": item_id,
                "from_price": window[0],
                "to_price": window[-1],
                "drop_pct": round(drop, 1),
                "series": window,
            })
    dips.sort(key=lambda d: d["drop_pct"], reverse=True)
    return dips
