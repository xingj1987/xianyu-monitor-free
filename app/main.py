"""闲鱼监控后端：FastAPI API + Web 后台 + 调度器。

启动：python -m app.main（或 uvicorn app.main:app --host 127.0.0.1 --port 8000）
数据目录：环境变量 XMP_DATA_DIR，默认 ./data
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import pipeline
from .db import DB
from .notify import Notifier
from .scheduler import Scheduler
from .scraper import load_state_info

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("XMP_DATA_DIR", ROOT / "data"))
STATE_PATH = DATA_DIR / "state" / "xianyu_state.json"
DB_PATH = DATA_DIR / "xianyu-monitor.db"

db = DB(DB_PATH)
scheduler = Scheduler(db, str(STATE_PATH))

app = FastAPI(title="闲鱼监控免费版")


def _hash_pw(password: str) -> str:
    return hashlib.sha256(("xmp:" + password).encode()).hexdigest()


def _ensure_admin() -> None:
    if not db.get_setting("admin_password_hash"):
        initial = os.environ.get("XMP_ADMIN_PASSWORD", "")
        if not initial:
            initial = secrets.token_urlsafe(9)
            (DATA_DIR / "admin_password.txt").write_text(
                f"闲鱼监控免费版管理员密码：{initial}\n登录后请在设置里修改。\n",
                encoding="utf-8",
            )
        db.set_setting("admin_password_hash", _hash_pw(initial))
        print(f"[首次启动] 管理员密码：{initial}（已写入 {DATA_DIR / 'admin_password.txt'}，登录后请修改）", flush=True)
    if not db.get_setting("auth_secret"):
        db.set_setting("auth_secret", secrets.token_hex(16))


def _make_token() -> str:
    secret = db.get_setting("auth_secret")
    pw_hash = db.get_setting("admin_password_hash")
    return hmac.new(secret.encode(), pw_hash.encode(), hashlib.sha256).hexdigest()


def require_auth(authorization: str | None) -> None:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="未登录")
    token = authorization[7:]
    if not hmac.compare_digest(token, _make_token()):
        raise HTTPException(status_code=401, detail="登录已失效")


@app.on_event("startup")
async def _startup() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    _ensure_admin()
    scheduler.start()
    db.log(0, "闲鱼监控免费版已启动")


@app.on_event("shutdown")
async def _shutdown() -> None:
    await scheduler.stop()


class LoginBody(BaseModel):
    password: str


@app.post("/api/login")
async def login(body: LoginBody):
    if _hash_pw(body.password) != db.get_setting("admin_password_hash"):
        raise HTTPException(status_code=401, detail="密码不正确")
    return {"token": _make_token()}


class TaskBody(BaseModel):
    name: str = ""
    mode: str = "watch"
    keyword: str = ""
    category: str = ""
    min_price: float = 0
    max_price: float = 0
    bargain_line: float = 0
    deal_threshold_pct: float = 15
    rules_text: str = ""
    blacklist_text: str = ""
    require_tags: str = ""
    personal_only: int = 1
    min_credit: int = 0
    decision_mode: str = "rules"
    provider_id: int | None = None
    ai_daily_limit: int = 200
    interval_min: int = 120
    offset_min: int = 0
    max_pages: int = 2
    sort_mode: str = "latest"
    enabled: int = 1


@app.get("/api/tasks")
async def list_tasks(authorization: str | None = Header(default=None)):
    require_auth(authorization)
    return db.list_tasks()


@app.post("/api/tasks")
async def create_task(body: TaskBody, authorization: str | None = Header(default=None)):
    require_auth(authorization)
    task_id = db.create_task(body.model_dump())
    db.log(task_id, f"任务「{body.name}」已创建")
    return {"id": task_id}


@app.put("/api/tasks/{task_id}")
async def update_task(task_id: int, body: TaskBody,
                      authorization: str | None = Header(default=None)):
    require_auth(authorization)
    if not db.get_task(task_id):
        raise HTTPException(status_code=404, detail="任务不存在")
    db.update_task(task_id, body.model_dump())
    return {"ok": True}


@app.delete("/api/tasks/{task_id}")
async def delete_task(task_id: int, authorization: str | None = Header(default=None)):
    require_auth(authorization)
    db.delete_task(task_id)
    return {"ok": True}


@app.post("/api/tasks/{task_id}/run")
async def run_task(task_id: int, authorization: str | None = Header(default=None)):
    require_auth(authorization)
    if not db.get_task(task_id):
        raise HTTPException(status_code=404, detail="任务不存在")
    result = await scheduler.run_now(task_id)
    return result


@app.post("/api/tasks/{task_id}/resume")
async def resume_task(task_id: int, authorization: str | None = Header(default=None)):
    require_auth(authorization)
    db.set_task_runtime(task_id, state="active", fail_count=0, cooldown_until=None)
    return {"ok": True}


@app.get("/api/results")
async def list_results(task_id: int | None = None, verdict: str | None = None,
                       limit: int = 100,
                       authorization: str | None = Header(default=None)):
    require_auth(authorization)
    return db.list_results(task_id=task_id, verdict=verdict, limit=limit)


class FeedbackBody(BaseModel):
    feedback: str  # correct / wrong / ""


@app.post("/api/results/{result_id}/feedback")
async def set_feedback(result_id: int, body: FeedbackBody,
                       authorization: str | None = Header(default=None)):
    require_auth(authorization)
    db.set_feedback(result_id, body.feedback or None)
    return {"ok": True}


@app.get("/api/deals")
async def deals(category: str | None = None,
                authorization: str | None = Header(default=None)):
    require_auth(authorization)
    return db.deals_board(category=category)


@app.get("/api/dips")
async def dips(authorization: str | None = Header(default=None)):
    """抄底榜：持续下跌的商品（末 3 次严格递减、累计跌幅 ≥10%）。"""
    require_auth(authorization)
    from .market import find_dips

    found = find_dips(db.price_series_by_item(days=30))
    out = []
    for d in found:
        item = db.get_item(d["item_id"]) or {}
        out.append({**d, "title": item.get("title", ""), "link": item.get("link", ""),
                    "image_url": item.get("image_url", ""),
                    "category": item.get("category", "")})
    return out


@app.get("/api/items/{item_id}/prices")
async def item_prices(item_id: str, authorization: str | None = Header(default=None)):
    require_auth(authorization)
    return db.item_price_series(item_id)


class ProviderBody(BaseModel):
    name: str = ""
    base_url: str = ""
    api_key: str = ""
    model: str = ""
    daily_token_limit: int = 0
    daily_call_limit: int = 0
    enabled: int = 1
    is_default: int = 0


@app.get("/api/providers")
async def list_providers(authorization: str | None = Header(default=None)):
    require_auth(authorization)
    return db.list_providers(mask_key=True)


@app.post("/api/providers")
async def create_provider(body: ProviderBody,
                          authorization: str | None = Header(default=None)):
    require_auth(authorization)
    pid = db.create_provider(body.model_dump())
    return {"id": pid}


@app.put("/api/providers/{pid}")
async def update_provider(pid: int, body: ProviderBody,
                          authorization: str | None = Header(default=None)):
    require_auth(authorization)
    if not db.get_provider(pid):
        raise HTTPException(status_code=404, detail="供应商不存在")
    db.update_provider(pid, body.model_dump())
    return {"ok": True}


@app.delete("/api/providers/{pid}")
async def delete_provider(pid: int, authorization: str | None = Header(default=None)):
    require_auth(authorization)
    db.delete_provider(pid)
    return {"ok": True}


@app.get("/api/usage")
async def usage(authorization: str | None = Header(default=None)):
    require_auth(authorization)
    return db.usage_by_provider_today()


class SettingsBody(BaseModel):
    pushplus_token: str = ""
    bark_url: str = ""
    seller_blacklist: str = ""
    term_blacklist: str = ""


@app.get("/api/settings")
async def get_settings(authorization: str | None = Header(default=None)):
    require_auth(authorization)
    return {
        "pushplus_token": db.get_setting("pushplus_token", ""),
        "bark_url": db.get_setting("bark_url", ""),
        "seller_blacklist": db.get_setting("seller_blacklist", ""),
        "term_blacklist": db.get_setting("term_blacklist", ""),
        "state": load_state_info(STATE_PATH),
    }


@app.post("/api/settings")
async def save_settings(body: SettingsBody,
                        authorization: str | None = Header(default=None)):
    require_auth(authorization)
    db.set_setting("pushplus_token", body.pushplus_token.strip())
    db.set_setting("bark_url", body.bark_url.strip())
    db.set_setting("seller_blacklist", body.seller_blacklist)
    db.set_setting("term_blacklist", body.term_blacklist)
    return {"ok": True}


class PasswordBody(BaseModel):
    password: str


@app.post("/api/settings/password")
async def change_password(body: PasswordBody,
                          authorization: str | None = Header(default=None)):
    require_auth(authorization)
    if len(body.password) < 6:
        raise HTTPException(status_code=400, detail="密码至少 6 位")
    db.set_setting("admin_password_hash", _hash_pw(body.password))
    return {"token": _make_token()}


@app.post("/api/settings/test-notify")
async def test_notify(authorization: str | None = Header(default=None)):
    require_auth(authorization)
    ok = Notifier(db).notify_system("测试通知", "看到这条说明通知渠道已通。")
    return {"ok": ok}


class StateBody(BaseModel):
    content: str


@app.post("/api/state")
async def import_state(body: StateBody,
                       authorization: str | None = Header(default=None)):
    require_auth(authorization)
    try:
        data = json.loads(body.content)
        if not isinstance(data, dict) or "cookies" not in data:
            raise ValueError("缺少 cookies 字段")
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"登录态文件格式不正确：{exc}")
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(body.content, encoding="utf-8")
    db.log(0, "闲鱼登录态已导入")
    # 登录态更新后自动恢复被暂停的任务
    for task in db.list_tasks():
        if task.get("state") == "paused":
            db.set_task_runtime(task["id"], state="active", fail_count=0)
    return {"ok": True, "state": load_state_info(STATE_PATH)}


@app.get("/api/logs")
async def logs(task_id: int | None = None, limit: int = 100,
               authorization: str | None = Header(default=None)):
    require_auth(authorization)
    return db.list_logs(task_id=task_id, limit=limit)


@app.post("/api/demo/run")
async def demo_run(authorization: str | None = Header(default=None)):
    """示例数据演示：不用登录态，先看判定与比价榜长什么样。"""
    require_auth(authorization)
    sample_path = ROOT / "samples" / "sample_items.json"
    data = json.loads(sample_path.read_text(encoding="utf-8"))
    # 建一个演示任务（若不存在）
    demo_task = next((t for t in db.list_tasks() if t["name"] == "示例演示（可删）"), None)
    if demo_task is None:
        tid = db.create_task({
            "name": "示例演示（可删）", "mode": "watch", "keyword": "EOS R6",
            "category": "相机", "min_price": 1500, "max_price": 2600,
            "bargain_line": 2400, "rules_text": "+r6\n-进水\n-维修\n*快门\n*验货宝",
            "personal_only": 1, "enabled": 0,
        })
        demo_task = db.get_task(tid)
    # 灌入历史观测价，让行情计算有样本
    for obs in data.get("history", []):
        db.upsert_item(obs)
    stats = pipeline.process_items(db, demo_task, data.get("items", []))
    return {"ok": True, "stats": stats}


@app.get("/")
async def index():
    return FileResponse(ROOT / "web" / "index.html")


app.mount("/web", StaticFiles(directory=str(ROOT / "web")), name="web")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=8000)
