"""解析层：搜索接口 JSON（路 A）+ DOM 卡片兜底（路 B）+ 详情解析（含描述全文）。

DOM 兜底逻辑继承已验证补丁（2026-12-05，issue #556）：
接口无 resultList 时从页面卡片 a[href*="/item?id="] 提取。
本模块提供纯函数版本（吃 HTML/JSON 字符串），供抓取器与单元测试共用。
"""
from __future__ import annotations

import json
import re
from html.parser import HTMLParser


def _to_float(value) -> float:
    if value is None:
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    m = re.search(r"[\d,]+\.?\d*", str(value).replace(",", ""))
    return float(m.group(0)) if m else 0.0


def _dig(data, *keys, default=None):
    cur = data
    for k in keys:
        if isinstance(cur, dict) and k in cur:
            cur = cur[k]
        else:
            return default
    return cur


def parse_search_json(payload: dict) -> list[dict]:
    """解析 mtop.taobao.idlemtopsearch.pc.search 响应。无 resultList 返回空。"""
    result_list = (
        _dig(payload, "data", "resultList")
        or _dig(payload, "data", "result_list")
        or []
    )
    items: list[dict] = []
    for entry in result_list:
        main = _dig(entry, "data", "item", "main", default={}) or {}
        ex = main.get("exContent") or {}
        click = main.get("clickParam") or {}
        args = click.get("args") or {}
        item_id = str(args.get("id") or ex.get("itemId") or "")
        if not item_id:
            continue
        price = _to_float(ex.get("price") or _dig(ex, "priceInfo", "price"))
        tags = []
        for tag in ex.get("tags") or []:
            if isinstance(tag, dict) and tag.get("text"):
                tags.append(str(tag["text"]))
            elif isinstance(tag, str):
                tags.append(tag)
        area = ex.get("area") or _dig(ex, "userInfo", "area") or ""
        seller = _dig(ex, "userInfo", "userNick") or ex.get("sellerNick") or ""
        image = ex.get("picUrl") or _dig(ex, "picInfo", "picUrl") or ""
        items.append({
            "item_id": item_id,
            "title": ex.get("title") or "",
            "price": price,
            "orig_price": _to_float(ex.get("origPrice")),
            "link": f"https://www.goofish.com/item?id={item_id}",
            "image_url": image,
            "images": [image] if image else [],
            "area": area,
            "seller_name": seller,
            "seller_type": "",
            "seller_credit": 0,
            "tags": tags,
            "description": "",
            "want_count": int(_to_float(ex.get("wantCount"))),
            "source": "api",
        })
    return items


class _CardParser(HTMLParser):
    """从 SSR 搜索页 HTML 提取商品卡片（DOM 兜底的纯函数版）。"""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.cards: list[dict] = []
        self._cur: dict | None = None
        self._depth = 0
        self._text_buf: list[str] = []
        self._img: str = ""

    def handle_starttag(self, tag, attrs):
        attr = dict(attrs)
        if tag == "a" and "/item?id=" in (attr.get("href") or ""):
            if self._cur is None:
                m = re.search(r"id=(\d+)", attr["href"])
                self._cur = {"item_id": m.group(1) if m else "", "href": attr["href"]}
                self._text_buf = []
                self._img = ""
                return
        if self._cur is not None and tag == "img" and not self._img:
            self._img = attr.get("src") or attr.get("data-src") or ""

    def handle_endtag(self, tag):
        if self._cur is not None and tag == "a":
            self._finish()

    def handle_data(self, data):
        if self._cur is not None:
            t = data.strip()
            if t:
                self._text_buf.append(t)

    def _finish(self):
        texts = self._text_buf
        card = self._cur
        self._cur = None
        if not card or not card.get("item_id"):
            return
        price = 0.0
        title = ""
        area = ""
        seller = ""
        tags: list[str] = []
        for t in texts:
            pm = re.match(r"^[¥￥]?\s*([\d,]+\.?\d*)$", t)
            if pm and price == 0:
                price = _to_float(pm.group(1))
                continue
            if t in ("包邮", "验货宝", "个人闲置", "新发布", "降价"):
                tags.append(t)
                continue
            if not title and len(t) >= 4:
                title = t
                continue
            if not area and len(t) <= 8 and re.search(r"[\u4e00-\u9fff]", t):
                area = t
            elif not seller:
                seller = t
        self.cards.append({
            "item_id": card["item_id"],
            "title": title,
            "price": price,
            "orig_price": 0.0,
            "link": f"https://www.goofish.com/item?id={card['item_id']}",
            "image_url": self._img,
            "images": [self._img] if self._img else [],
            "area": area,
            "seller_name": seller,
            "seller_type": "personal" if "个人闲置" in tags else "",
            "seller_credit": 0,
            "tags": tags,
            "description": "",
            "want_count": 0,
            "source": "dom",
        })


def parse_dom_html(html: str) -> list[dict]:
    parser = _CardParser()
    parser.feed(html or "")
    seen: set[str] = set()
    out: list[dict] = []
    for c in parser.cards:
        if c["item_id"] and c["item_id"] not in seen:
            seen.add(c["item_id"])
            out.append(c)
    return out


# 页面内执行的 DOM 提取脚本（抓取器用，与补丁版同思路）
DOM_ITEMS_JS = """
() => {
  const cards = [];
  const seen = new Set();
  document.querySelectorAll('a[href*="/item?id="]').forEach(a => {
    const m = a.href.match(/id=(\\d+)/);
    if (!m || seen.has(m[1])) return;
    seen.add(m[1]);
    const text = (a.innerText || '').split('\\n').map(s => s.trim()).filter(Boolean);
    const img = a.querySelector('img');
    cards.push({
      item_id: m[1],
      title: text.find(t => t.length >= 4 && !/^[¥￥]?[\\d,.]+$/.test(t)) || '',
      price: (text.find(t => /^[¥￥]?[\\d,.]+$/.test(t)) || '').replace(/[^\\d.]/g, ''),
      image: img ? (img.src || img.getAttribute('data-src') || '') : '',
      texts: text,
    });
  });
  return cards;
}
"""


def dom_raw_to_items(raw_cards: list[dict]) -> list[dict]:
    items = []
    for c in raw_cards or []:
        texts = c.get("texts") or []
        tags = [t for t in texts if t in ("包邮", "验货宝", "个人闲置", "新发布", "降价")]
        items.append({
            "item_id": str(c.get("item_id") or ""),
            "title": c.get("title") or "",
            "price": _to_float(c.get("price")),
            "orig_price": 0.0,
            "link": f"https://www.goofish.com/item?id={c.get('item_id')}",
            "image_url": c.get("image") or "",
            "images": [c["image"]] if c.get("image") else [],
            "area": "",
            "seller_name": "",
            "seller_type": "personal" if "个人闲置" in tags else "",
            "seller_credit": 0,
            "tags": tags,
            "description": "",
            "want_count": 0,
            "source": "dom",
        })
    return [i for i in items if i["item_id"]]


def parse_detail_json(payload: dict) -> dict:
    """解析详情接口：描述全文、图片、想要人数、卖家信用（补丁补齐描述）。"""
    item_do = _dig(payload, "data", "itemDO", default={}) or {}
    seller_do = _dig(payload, "data", "sellerDO", default={}) or {}
    images = []
    for img in item_do.get("imageInfos") or []:
        url = img.get("url") if isinstance(img, dict) else str(img)
        if url:
            images.append(url)
    credit = _dig(seller_do, "zhimaCreditInfo", "creditScore") or seller_do.get("creditScore") or 0
    return {
        "description": item_do.get("desc") or "",
        "images": images,
        "want_count": int(_to_float(item_do.get("wantCnt") or item_do.get("wantCount"))),
        "seller_credit": int(_to_float(credit)),
        "seller_type": "merchant" if seller_do.get("isMerchant") else "personal",
        "seller_name": seller_do.get("nick") or "",
    }


def merge_detail(item: dict, detail: dict) -> dict:
    merged = dict(item)
    if detail.get("description"):
        merged["description"] = detail["description"]
    if detail.get("images"):
        merged["images"] = detail["images"]
        merged["image_url"] = detail["images"][0]
    if detail.get("want_count"):
        merged["want_count"] = detail["want_count"]
    if detail.get("seller_credit"):
        merged["seller_credit"] = detail["seller_credit"]
    if detail.get("seller_type"):
        merged["seller_type"] = detail["seller_type"]
    if detail.get("seller_name") and not merged.get("seller_name"):
        merged["seller_name"] = detail["seller_name"]
    return merged


def detect_risk_control(payload_text: str) -> bool:
    if not payload_text:
        return False
    return (
        "FAIL_SYS_USER_VALIDATE" in payload_text
        or "baxia-dialog" in payload_text
        or "RGV587" in payload_text
    )


def parse_json_safe(text: str) -> dict | None:
    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else None
    except Exception:
        return None
