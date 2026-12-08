"""抓取器：Playwright 双路（接口拦截优先 + DOM 兜底），风控真停。

真实抓取需本机登录态 state/xianyu_state.json（扩展导出）。
Playwright 延迟导入：无浏览器环境时模块仍可导入（测试/冒烟走样本管线）。
"""
from __future__ import annotations

import asyncio
import json
import random
from pathlib import Path
from urllib.parse import quote

from . import parsers

SEARCH_API = "mtop.taobao.idlemtopsearch.pc.search"
DETAIL_API = "mtop.taobao.idle.pc.detail"


class RiskControlError(Exception):
    """闲鱼风控（FAIL_SYS_USER_VALIDATE / baxia 验证）：立即停任务。"""


class LoginRequiredError(Exception):
    """登录态失效：停任务，提示重新导出登录态。"""


async def _sleep(lo: float, hi: float) -> None:
    await asyncio.sleep(random.uniform(lo, hi))


class Scraper:
    def __init__(self, state_path: str | Path, headless: bool = True,
                 log=lambda msg: None):
        self.state_path = Path(state_path)
        self.headless = headless
        self.log = log

    def has_state(self) -> bool:
        return self.state_path.exists() and self.state_path.stat().st_size > 10

    async def scrape_task(self, task: dict, detail_limit: int = 30,
                          seller_blacklist: list[str] | None = None) -> list[dict]:
        """抓一个任务：搜索（双路）→ 价格带初筛 → 详情补全。返回商品列表。
        黑名单卖家在详情抓取前拦截（省请求量，super 两级黑名单爬取期拦截）。"""
        self.last_health = {"api_payloads": 0, "dom_cards": 0, "suspect_broken": False}
        blacklist = set(seller_blacklist or [])
        if not self.has_state():
            raise LoginRequiredError("未导入闲鱼登录态（state/xianyu_state.json 不存在）")
        from playwright.async_api import async_playwright  # 延迟导入

        keyword = task.get("keyword", "")
        max_pages = int(task.get("max_pages") or 2)
        sort_latest = task.get("sort_mode") != "comprehensive"
        items: list[dict] = []
        seen: set[str] = set()

        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel="chrome", headless=self.headless)
            context = await browser.new_context(
                storage_state=str(self.state_path),
                user_agent=("Mozilla/5.0 (Linux; Android 13; Pixel 7) "
                            "AppleWebKit/537.36 (KHTML, like Gecko) "
                            "Chrome/124.0 Mobile Safari/537.36"),
                viewport={"width": 412, "height": 915},
                locale="zh-CN",
                timezone_id="Asia/Shanghai",
            )
            page = await context.new_page()
            api_payloads: list[dict] = []

            async def on_response(resp):
                try:
                    if SEARCH_API in resp.url:
                        text = await resp.text()
                        if parsers.detect_risk_control(text):
                            raise RiskControlError("FAIL_SYS_USER_VALIDATE")
                        data = parsers.parse_json_safe(text)
                        if data:
                            api_payloads.append(data)
                except RiskControlError:
                    raise
                except Exception:
                    pass

            page.on("response", on_response)
            try:
                await page.goto("https://www.goofish.com/", wait_until="domcontentloaded")
                await _sleep(1.5, 3.0)
                if "passport" in page.url or "mini_login" in page.url:
                    raise LoginRequiredError("登录态已失效，请重新导出")
                search_url = f"https://www.goofish.com/search?q={quote(keyword)}"
                await page.goto(search_url, wait_until="domcontentloaded")
                await _sleep(2.0, 4.0)
                if await page.query_selector(".baxia-dialog"):
                    raise RiskControlError("baxia-dialog")
                if sort_latest:
                    await self._click_text(page, "最新")
                if task.get("personal_only"):
                    await self._click_text(page, "个人闲置")
                if "验货宝" in (task.get("require_tags") or ""):
                    await self._click_text(page, "验货宝")
                for page_no in range(max_pages):
                    self.last_health["api_payloads"] += len(api_payloads)
                    page_items = self._collect(api_payloads, seen)
                    if not page_items:
                        raw = await page.evaluate(parsers.DOM_ITEMS_JS)
                        self.last_health["dom_cards"] += len(raw or [])
                        page_items = [i for i in parsers.dom_raw_to_items(raw)
                                      if i["item_id"] not in seen]
                        for i in page_items:
                            seen.add(i["item_id"])
                        self.log(f"DOM 兜底解析到 {len(page_items)} 条（第 {page_no + 1} 页）")
                    items.extend(page_items)
                    if page_no + 1 < max_pages:
                        await _sleep(10, 15)
                        await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                        await _sleep(2, 4)
                # 详情补全（价格带内、限量）
                detailed = 0
                for item in items:
                    if detailed >= detail_limit:
                        break
                    if item.get("seller_name") in blacklist:
                        continue  # 黑名单卖家爬取期拦截，不抓详情
                    if not self._in_band(task, item):
                        continue
                    try:
                        detail = await self._fetch_detail(page, item["item_id"])
                        item.update({k: v for k, v in parsers.merge_detail(item, detail).items()})
                        detailed += 1
                    except RiskControlError:
                        raise  # 风控真停，不吞（补丁 v2 行为）
                    except Exception as exc:
                        self.log(f"详情抓取失败 {item['item_id']}: {exc}")
                    await _sleep(5, 10)
            finally:
                await browser.close()
        self.last_health["suspect_broken"] = (
            self.last_health["api_payloads"] == 0 and self.last_health["dom_cards"] == 0
        )
        return items

    def _collect(self, payloads: list[dict], seen: set[str]) -> list[dict]:
        out = []
        for payload in payloads:
            for item in parsers.parse_search_json(payload):
                if item["item_id"] not in seen:
                    seen.add(item["item_id"])
                    out.append(item)
        payloads.clear()
        return out

    @staticmethod
    def _in_band(task: dict, item: dict) -> bool:
        price = float(item.get("price") or 0)
        lo = float(task.get("min_price") or 0)
        hi = float(task.get("max_price") or 0)
        return price > 0 and (not lo or price >= lo) and (not hi or price <= hi)

    async def _click_text(self, page, text: str) -> None:
        try:
            el = await page.query_selector(f"text={text}")
            if el:
                await el.click()
                await _sleep(1.5, 3.0)
        except Exception:
            pass

    async def _fetch_detail(self, page, item_id: str) -> dict:
        detail_payload: dict = {}

        async def on_resp(resp):
            try:
                if DETAIL_API in resp.url:
                    text = await resp.text()
                    if parsers.detect_risk_control(text):
                        raise RiskControlError("FAIL_SYS_USER_VALIDATE")
                    data = parsers.parse_json_safe(text)
                    if data:
                        detail_payload.update(data)
            except RiskControlError:
                raise
            except Exception:
                pass

        page.on("response", on_resp)
        try:
            await page.goto(f"https://www.goofish.com/item?id={item_id}",
                            wait_until="domcontentloaded")
            await _sleep(1.5, 3.0)
            if await page.query_selector(".baxia-dialog"):
                raise RiskControlError("baxia-dialog")
        finally:
            page.remove_listener("response", on_resp)
        if detail_payload:
            return parsers.parse_detail_json(detail_payload)
        # 接口无详情时从页面文本兜底取描述
        try:
            desc = await page.evaluate(
                "() => { const el = document.querySelector('[class*=desc],[class*=Desc]');"
                " return el ? el.innerText : ''; }"
            )
        except Exception:
            desc = ""
        return {"description": desc or "", "images": [], "want_count": 0,
                "seller_credit": 0, "seller_type": "", "seller_name": ""}


def load_state_info(state_path: str | Path) -> dict:
    p = Path(state_path)
    if not p.exists():
        return {"exists": False}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        cookies = data.get("cookies") or []
        return {"exists": True, "cookies": len(cookies),
                "size": p.stat().st_size}
    except Exception:
        return {"exists": True, "cookies": 0, "size": p.stat().st_size, "parse_error": True}
