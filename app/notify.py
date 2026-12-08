"""通知：PushPlus（微信）/ Bark（iPhone）。好价加急单推，常规每轮汇总。"""
from __future__ import annotations

import httpx


def _mobile_link(link: str) -> str:
    return link


def send_pushplus(token: str, title: str, content: str,
                  transport: httpx.BaseTransport | None = None) -> bool:
    if not token:
        return False
    try:
        with httpx.Client(timeout=15, transport=transport) as client:
            resp = client.post(
                "https://www.pushplus.plus/send",
                json={"token": token, "title": title, "content": content,
                      "template": "markdown"},
            )
        return resp.status_code == 200 and (resp.json().get("code") == 200)
    except Exception:
        return False


def send_bark(bark_url: str, title: str, body: str, link: str = "",
              transport: httpx.BaseTransport | None = None) -> bool:
    if not bark_url:
        return False
    base = bark_url.rstrip("/")
    try:
        with httpx.Client(timeout=15, transport=transport) as client:
            resp = client.post(
                f"{base}",
                json={"title": title, "body": body, "url": link,
                      "group": "闲鱼监控免费版"},
            )
        return resp.status_code == 200
    except Exception:
        return False


class Notifier:
    def __init__(self, db, transport: httpx.BaseTransport | None = None):
        self.db = db
        self.transport = transport

    def _channels(self) -> tuple[str, str]:
        return (
            self.db.get_setting("pushplus_token", ""),
            self.db.get_setting("bark_url", ""),
        )

    def send(self, title: str, content: str, link: str = "") -> bool:
        pushplus_token, bark_url = self._channels()
        ok = False
        if pushplus_token:
            ok = send_pushplus(pushplus_token, title, content, self.transport) or ok
        if bark_url:
            ok = send_bark(bark_url, title, content, link, self.transport) or ok
        return ok

    def notify_bargain(self, task: dict, item: dict, verdict) -> bool:
        deal = ""
        if verdict.deal_pct is not None:
            deal = f"，低于行情 {verdict.deal_pct:.1f}%"
        title = f"🔥 好价 ¥{item.get('price', 0):g}｜{item.get('title', '')[:30]}"
        lines = [
            f"**{item.get('title', '')}**",
            f"价格 ¥{item.get('price', 0):g}{deal}",
            f"任务：{task.get('name', '')}｜卖家：{item.get('seller_name', '')}"
            f"（信用 {item.get('seller_credit', 0) or '未知'}）",
            "理由：" + "；".join(verdict.reasons[:4]),
        ]
        if verdict.risks:
            lines.append("风险：" + "；".join(verdict.risks[:3]))
        lines.append(f"[打开商品]({_mobile_link(item.get('link', ''))})")
        return self.send(title, "\n\n".join(lines), item.get("link", ""))

    def notify_digest(self, task: dict, entries: list[tuple[dict, object]]) -> bool:
        if not entries:
            return False
        title = f"闲鱼监控：{task.get('name', '')} 新增 {len(entries)} 件推荐"
        lines = []
        for item, verdict in entries[:10]:
            deal = f"（低于行情 {verdict.deal_pct:.1f}%）" if verdict.deal_pct is not None else ""
            lines.append(
                f"- ¥{item.get('price', 0):g}{deal} {item.get('title', '')[:40]} "
                f"[链接]({_mobile_link(item.get('link', ''))})"
            )
        if len(entries) > 10:
            lines.append(f"……另有 {len(entries) - 10} 件，见后台结果列表")
        return self.send(title, "\n".join(lines))

    def notify_system(self, title: str, content: str) -> bool:
        return self.send(f"闲鱼监控免费版：{title}", content)
