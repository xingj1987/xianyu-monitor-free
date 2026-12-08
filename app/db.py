"""SQLite 存储层：任务、商品、价格历史、结果、AI 供应商与用量、日志。"""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    mode TEXT NOT NULL DEFAULT 'watch',
    keyword TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT '',
    min_price REAL NOT NULL DEFAULT 0,
    max_price REAL NOT NULL DEFAULT 0,
    bargain_line REAL NOT NULL DEFAULT 0,
    deal_threshold_pct REAL NOT NULL DEFAULT 15,
    rules_text TEXT NOT NULL DEFAULT '',
    blacklist_text TEXT NOT NULL DEFAULT '',
    require_tags TEXT NOT NULL DEFAULT '',
    personal_only INTEGER NOT NULL DEFAULT 1,
    min_credit INTEGER NOT NULL DEFAULT 0,
    decision_mode TEXT NOT NULL DEFAULT 'rules',
    provider_id INTEGER,
    ai_daily_limit INTEGER NOT NULL DEFAULT 200,
    interval_min INTEGER NOT NULL DEFAULT 120,
    offset_min INTEGER NOT NULL DEFAULT 0,
    max_pages INTEGER NOT NULL DEFAULT 2,
    sort_mode TEXT NOT NULL DEFAULT 'latest',
    enabled INTEGER NOT NULL DEFAULT 1,
    state TEXT NOT NULL DEFAULT 'active',
    cooldown_until TEXT,
    fail_count INTEGER NOT NULL DEFAULT 0,
    empty_streak INTEGER NOT NULL DEFAULT 0,
    last_run_at TEXT,
    next_run_at TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS items (
    item_id TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    price REAL NOT NULL DEFAULT 0,
    orig_price REAL NOT NULL DEFAULT 0,
    link TEXT NOT NULL DEFAULT '',
    image_url TEXT NOT NULL DEFAULT '',
    images_json TEXT NOT NULL DEFAULT '[]',
    area TEXT NOT NULL DEFAULT '',
    seller_name TEXT NOT NULL DEFAULT '',
    seller_type TEXT NOT NULL DEFAULT '',
    seller_credit INTEGER NOT NULL DEFAULT 0,
    tags_json TEXT NOT NULL DEFAULT '[]',
    description TEXT NOT NULL DEFAULT '',
    want_count INTEGER NOT NULL DEFAULT 0,
    category TEXT NOT NULL DEFAULT '',
    model_key TEXT NOT NULL DEFAULT '',
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    last_price REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS price_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT '',
    model_key TEXT NOT NULL DEFAULT '',
    price REAL NOT NULL,
    seen_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ph_model ON price_history(category, model_key, seen_at);
CREATE TABLE IF NOT EXISTS results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL,
    item_id TEXT NOT NULL,
    verdict TEXT NOT NULL DEFAULT 'reject',
    score REAL NOT NULL DEFAULT 0,
    level TEXT NOT NULL DEFAULT '',
    subscores_json TEXT NOT NULL DEFAULT '{}',
    deal_pct REAL,
    judge_mode TEXT NOT NULL DEFAULT 'rules',
    reasons_json TEXT NOT NULL DEFAULT '[]',
    risks_json TEXT NOT NULL DEFAULT '[]',
    ai_verdict_json TEXT,
    vision INTEGER NOT NULL DEFAULT 0,
    degrade_reason TEXT NOT NULL DEFAULT '',
    notified INTEGER NOT NULL DEFAULT 0,
    notify_kind TEXT NOT NULL DEFAULT 'none',
    user_feedback TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_results_task ON results(task_id, created_at);
CREATE TABLE IF NOT EXISTS ai_providers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    base_url TEXT NOT NULL DEFAULT '',
    api_key TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    daily_token_limit INTEGER NOT NULL DEFAULT 0,
    daily_call_limit INTEGER NOT NULL DEFAULT 0,
    enabled INTEGER NOT NULL DEFAULT 1,
    is_default INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ai_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    provider_id INTEGER NOT NULL,
    task_id INTEGER NOT NULL DEFAULT 0,
    date TEXT NOT NULL,
    calls INTEGER NOT NULL DEFAULT 0,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    UNIQUE(provider_id, task_id, date)
);
CREATE TABLE IF NOT EXISTS ai_cache (
    cache_key TEXT PRIMARY KEY,
    verdict_json TEXT NOT NULL,
    provider_name TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS notified_items (
    item_id TEXT NOT NULL,
    price REAL NOT NULL,
    notified_at TEXT NOT NULL,
    PRIMARY KEY(item_id, price)
);
CREATE TABLE IF NOT EXISTS run_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL DEFAULT 0,
    level TEXT NOT NULL DEFAULT 'info',
    message TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT ''
);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def today_str() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%d")


class DB:
    def __init__(self, path: str | Path):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        with self._lock:
            self.conn.executescript(SCHEMA)
            self.conn.commit()

    # ---------- 通用 ----------
    def _execute(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        with self._lock:
            cur = self.conn.execute(sql, params)
            self.conn.commit()
            return cur

    def _query(self, sql: str, params: tuple = ()) -> list[dict]:
        with self._lock:
            rows = self.conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def _query_one(self, sql: str, params: tuple = ()) -> dict | None:
        rows = self._query(sql, params)
        return rows[0] if rows else None

    # ---------- settings ----------
    def get_setting(self, key: str, default: str = "") -> str:
        row = self._query_one("SELECT value FROM settings WHERE key=?", (key,))
        return row["value"] if row else default

    def set_setting(self, key: str, value: str) -> None:
        self._execute(
            "INSERT INTO settings(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )

    # ---------- tasks ----------
    TASK_FIELDS = [
        "name", "mode", "keyword", "category", "min_price", "max_price",
        "bargain_line", "deal_threshold_pct", "rules_text", "blacklist_text",
        "require_tags", "personal_only",
        "min_credit", "decision_mode", "provider_id", "ai_daily_limit",
        "interval_min", "offset_min", "max_pages", "sort_mode", "enabled",
    ]

    def create_task(self, data: dict) -> int:
        cols = [f for f in self.TASK_FIELDS if f in data]
        vals = [data[f] for f in cols]
        cols.append("created_at")
        vals.append(now_iso())
        sql = f"INSERT INTO tasks({','.join(cols)}) VALUES({','.join('?'*len(cols))})"
        cur = self._execute(sql, tuple(vals))
        return int(cur.lastrowid)

    def update_task(self, task_id: int, data: dict) -> None:
        cols = [f for f in self.TASK_FIELDS if f in data]
        if not cols:
            return
        sets = ",".join(f"{c}=?" for c in cols)
        self._execute(
            f"UPDATE tasks SET {sets} WHERE id=?",
            tuple(data[c] for c in cols) + (task_id,),
        )

    def delete_task(self, task_id: int) -> None:
        self._execute("DELETE FROM tasks WHERE id=?", (task_id,))

    def get_task(self, task_id: int) -> dict | None:
        return self._query_one("SELECT * FROM tasks WHERE id=?", (task_id,))

    def list_tasks(self) -> list[dict]:
        return self._query("SELECT * FROM tasks ORDER BY id")

    def set_task_runtime(self, task_id: int, **fields) -> None:
        allowed = {"state", "cooldown_until", "fail_count", "empty_streak",
                   "last_run_at", "next_run_at"}
        cols = [f for f in fields if f in allowed]
        if not cols:
            return
        sets = ",".join(f"{c}=?" for c in cols)
        self._execute(
            f"UPDATE tasks SET {sets} WHERE id=?",
            tuple(fields[c] for c in cols) + (task_id,),
        )

    # ---------- items / price history ----------
    def upsert_item(self, item: dict) -> bool:
        """写入/更新商品并记录价格观测。返回是否为新商品。"""
        existing = self._query_one(
            "SELECT item_id, last_price FROM items WHERE item_id=?", (item["item_id"],)
        )
        ts = now_iso()
        images = item.get("images") or ([item["image_url"]] if item.get("image_url") else [])
        tags = item.get("tags") or []
        if existing is None:
            self._execute(
                """INSERT INTO items(item_id,title,price,orig_price,link,image_url,images_json,
                   area,seller_name,seller_type,seller_credit,tags_json,description,want_count,
                   category,model_key,first_seen_at,last_seen_at,last_price)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    item["item_id"], item.get("title", ""), item.get("price", 0),
                    item.get("orig_price", 0), item.get("link", ""), item.get("image_url", ""),
                    json.dumps(images, ensure_ascii=False), item.get("area", ""),
                    item.get("seller_name", ""), item.get("seller_type", ""),
                    item.get("seller_credit", 0), json.dumps(tags, ensure_ascii=False),
                    item.get("description", ""), item.get("want_count", 0),
                    item.get("category", ""), item.get("model_key", ""), ts, ts,
                    item.get("price", 0),
                ),
            )
            is_new = True
        else:
            self._execute(
                """UPDATE items SET title=?,price=?,link=?,image_url=?,images_json=?,area=?,
                   seller_name=?,seller_type=?,seller_credit=?,tags_json=?,
                   description=CASE WHEN ?<>'' THEN ? ELSE description END,
                   want_count=?,category=?,model_key=?,last_seen_at=?,last_price=?
                   WHERE item_id=?""",
                (
                    item.get("title", ""), item.get("price", 0), item.get("link", ""),
                    item.get("image_url", ""), json.dumps(images, ensure_ascii=False),
                    item.get("area", ""), item.get("seller_name", ""),
                    item.get("seller_type", ""), item.get("seller_credit", 0),
                    json.dumps(tags, ensure_ascii=False),
                    item.get("description", ""), item.get("description", ""),
                    item.get("want_count", 0), item.get("category", ""),
                    item.get("model_key", ""), ts, item.get("price", 0), item["item_id"],
                ),
            )
            is_new = False
        if item.get("price", 0) > 0:
            self._execute(
                "INSERT INTO price_history(item_id,category,model_key,price,seen_at) VALUES(?,?,?,?,?)",
                (item["item_id"], item.get("category", ""), item.get("model_key", ""),
                 item["price"], ts),
            )
        return is_new

    def get_item(self, item_id: str) -> dict | None:
        return self._query_one("SELECT * FROM items WHERE item_id=?", (item_id,))

    def price_history(self, category: str, model_key: str, days: int = 30) -> list[float]:
        rows = self._query(
            """SELECT price FROM price_history WHERE category=? AND model_key=?
               AND seen_at >= datetime('now', ?) ORDER BY price""",
            (category, model_key, f"-{int(days)} days"),
        )
        return [r["price"] for r in rows]

    def item_price_series(self, item_id: str, limit: int = 60) -> list[dict]:
        return self._query(
            "SELECT price, seen_at FROM price_history WHERE item_id=? ORDER BY seen_at DESC LIMIT ?",
            (item_id, limit),
        )

    # ---------- results ----------
    def add_result(self, task_id: int, item_id: str, verdict: dict) -> int:
        cur = self._execute(
            """INSERT INTO results(task_id,item_id,verdict,score,level,subscores_json,deal_pct,judge_mode,
               reasons_json,risks_json,ai_verdict_json,vision,degrade_reason,created_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                task_id, item_id,
                "recommend" if verdict.get("recommend") else "reject",
                verdict.get("score", 0), verdict.get("level", ""),
                json.dumps(verdict.get("subscores", {}), ensure_ascii=False),
                verdict.get("deal_pct"),
                verdict.get("judge_mode", "rules"),
                json.dumps(verdict.get("reasons", []), ensure_ascii=False),
                json.dumps(verdict.get("risks", []), ensure_ascii=False),
                json.dumps(verdict["ai_verdict"], ensure_ascii=False) if verdict.get("ai_verdict") else None,
                1 if verdict.get("vision") else 0,
                verdict.get("degrade_reason", ""), now_iso(),
            ),
        )
        return int(cur.lastrowid)

    def mark_notified(self, result_id: int, kind: str) -> None:
        self._execute(
            "UPDATE results SET notified=1, notify_kind=? WHERE id=?", (kind, result_id)
        )

    def set_feedback(self, result_id: int, feedback: str) -> None:
        self._execute(
            "UPDATE results SET user_feedback=? WHERE id=?", (feedback, result_id)
        )

    def list_results(self, task_id: int | None = None, verdict: str | None = None,
                     limit: int = 100) -> list[dict]:
        sql = """SELECT r.*, i.title, i.price, i.link, i.image_url, i.seller_name,
                        i.seller_credit, i.category, i.model_key, t.name AS task_name
                 FROM results r JOIN items i ON i.item_id=r.item_id
                 LEFT JOIN tasks t ON t.id=r.task_id WHERE 1=1"""
        params: list = []
        if task_id:
            sql += " AND r.task_id=?"
            params.append(task_id)
        if verdict:
            sql += " AND r.verdict=?"
            params.append(verdict)
        sql += " ORDER BY r.id DESC LIMIT ?"
        params.append(limit)
        return self._query(sql, tuple(params))

    def last_notified_price(self, task_id: int, item_id: str) -> float | None:
        """该商品最近一次推送时的价格（来自 notified_items，而非商品当前价）。"""
        row = self._query_one(
            """SELECT price FROM notified_items WHERE item_id=?
               ORDER BY notified_at DESC LIMIT 1""",
            (item_id,),
        )
        return row["price"] if row else None

    def deals_board(self, category: str | None = None, limit: int = 50) -> list[dict]:
        """比价榜：已判定推荐且有 deal_pct 的最新结果，按低于行情幅度排序。"""
        sql = """SELECT r.*, i.title, i.price, i.link, i.image_url, i.seller_name,
                        i.category, i.model_key
                 FROM results r JOIN items i ON i.item_id=r.item_id
                 WHERE r.verdict='recommend' AND r.deal_pct IS NOT NULL
                   AND r.id IN (SELECT MAX(id) FROM results GROUP BY task_id, item_id)"""
        params: list = []
        if category:
            sql += " AND i.category=?"
            params.append(category)
        sql += " ORDER BY r.deal_pct DESC LIMIT ?"
        params.append(limit)
        return self._query(sql, tuple(params))

    # ---------- AI providers / usage ----------
    def create_provider(self, data: dict) -> int:
        if data.get("is_default"):
            self._execute("UPDATE ai_providers SET is_default=0")
        cur = self._execute(
            """INSERT INTO ai_providers(name,base_url,api_key,model,daily_token_limit,
               daily_call_limit,enabled,is_default,created_at) VALUES(?,?,?,?,?,?,?,?,?)""",
            (
                data.get("name", ""), data.get("base_url", ""), data.get("api_key", ""),
                data.get("model", ""), data.get("daily_token_limit", 0),
                data.get("daily_call_limit", 0), data.get("enabled", 1),
                data.get("is_default", 0), now_iso(),
            ),
        )
        return int(cur.lastrowid)

    def update_provider(self, pid: int, data: dict) -> None:
        if data.get("is_default"):
            self._execute("UPDATE ai_providers SET is_default=0")
        fields = ["name", "base_url", "model", "daily_token_limit",
                  "daily_call_limit", "enabled", "is_default"]
        cols = [f for f in fields if f in data]
        if data.get("api_key"):  # 空字符串表示不修改 key
            cols.append("api_key")
            data = dict(data)
        if not cols:
            return
        sets = ",".join(f"{c}=?" for c in cols)
        self._execute(
            f"UPDATE ai_providers SET {sets} WHERE id=?",
            tuple(data[c] for c in cols) + (pid,),
        )

    def delete_provider(self, pid: int) -> None:
        self._execute("DELETE FROM ai_providers WHERE id=?", (pid,))

    def get_provider(self, pid: int) -> dict | None:
        return self._query_one("SELECT * FROM ai_providers WHERE id=?", (pid,))

    def default_provider(self) -> dict | None:
        return self._query_one(
            "SELECT * FROM ai_providers WHERE is_default=1 AND enabled=1 ORDER BY id LIMIT 1"
        ) or self._query_one(
            "SELECT * FROM ai_providers WHERE enabled=1 ORDER BY id LIMIT 1"
        )

    def list_providers(self, mask_key: bool = True) -> list[dict]:
        rows = self._query("SELECT * FROM ai_providers ORDER BY id")
        if mask_key:
            for r in rows:
                k = r.get("api_key") or ""
                r["api_key"] = ("••••" + k[-4:]) if len(k) > 4 else ("已设置" if k else "")
                r["has_key"] = bool(k)
        return rows

    def record_usage(self, provider_id: int, task_id: int,
                     prompt_tokens: int, completion_tokens: int) -> None:
        self._execute(
            """INSERT INTO ai_usage(provider_id,task_id,date,calls,prompt_tokens,completion_tokens)
               VALUES(?,?,?,1,?,?)
               ON CONFLICT(provider_id,task_id,date) DO UPDATE SET
                 calls=calls+1,
                 prompt_tokens=prompt_tokens+excluded.prompt_tokens,
                 completion_tokens=completion_tokens+excluded.completion_tokens""",
            (provider_id, task_id, today_str(), prompt_tokens, completion_tokens),
        )

    def usage_today(self, provider_id: int | None = None,
                    task_id: int | None = None) -> dict:
        sql = """SELECT COALESCE(SUM(calls),0) AS calls,
                        COALESCE(SUM(prompt_tokens),0) AS prompt_tokens,
                        COALESCE(SUM(completion_tokens),0) AS completion_tokens
                 FROM ai_usage WHERE date=?"""
        params: list = [today_str()]
        if provider_id is not None:
            sql += " AND provider_id=?"
            params.append(provider_id)
        if task_id is not None:
            sql += " AND task_id=?"
            params.append(task_id)
        row = self._query_one(sql, tuple(params)) or {}
        row["total_tokens"] = row.get("prompt_tokens", 0) + row.get("completion_tokens", 0)
        return row

    def usage_by_provider_today(self) -> list[dict]:
        return self._query(
            """SELECT p.id, p.name, p.model, p.daily_token_limit, p.daily_call_limit,
                      COALESCE(SUM(u.calls),0) AS calls,
                      COALESCE(SUM(u.prompt_tokens+u.completion_tokens),0) AS tokens
               FROM ai_providers p LEFT JOIN ai_usage u
                 ON u.provider_id=p.id AND u.date=?
               GROUP BY p.id ORDER BY p.id""",
            (today_str(),),
        )

    # ---------- AI 缓存（跨任务，super 零件） ----------
    def cache_get(self, cache_key: str, ttl_hours: int = 24) -> dict | None:
        row = self._query_one(
            """SELECT verdict_json, provider_name FROM ai_cache
               WHERE cache_key=? AND created_at >= datetime('now', ?)""",
            (cache_key, f"-{int(ttl_hours)} hours"),
        )
        if not row:
            return None
        try:
            verdict = json.loads(row["verdict_json"])
        except Exception:
            return None
        verdict["_provider_name"] = row["provider_name"]
        return verdict

    def cache_put(self, cache_key: str, verdict: dict, provider_name: str) -> None:
        self._execute(
            """INSERT INTO ai_cache(cache_key,verdict_json,provider_name,created_at)
               VALUES(?,?,?,?) ON CONFLICT(cache_key) DO UPDATE SET
                 verdict_json=excluded.verdict_json,
                 provider_name=excluded.provider_name,
                 created_at=excluded.created_at""",
            (cache_key, json.dumps(verdict, ensure_ascii=False), provider_name, now_iso()),
        )

    # ---------- 跨任务通知去重（super 零件） ----------
    def was_notified(self, item_id: str, price: float, window_hours: int = 24) -> bool:
        row = self._query_one(
            """SELECT 1 AS x FROM notified_items
               WHERE item_id=? AND price=? AND notified_at >= datetime('now', ?)""",
            (item_id, price, f"-{int(window_hours)} hours"),
        )
        return row is not None

    def mark_item_notified(self, item_id: str, price: float) -> None:
        self._execute(
            """INSERT INTO notified_items(item_id,price,notified_at) VALUES(?,?,?)
               ON CONFLICT(item_id,price) DO UPDATE SET notified_at=excluded.notified_at""",
            (item_id, price, now_iso()),
        )

    # ---------- 卖家反馈统计（QB 打标闭环轻量版） ----------
    def seller_feedback(self, seller_name: str) -> dict:
        if not seller_name:
            return {"correct": 0, "wrong": 0}
        row = self._query_one(
            """SELECT
                 SUM(CASE WHEN r.user_feedback='correct' THEN 1 ELSE 0 END) AS correct,
                 SUM(CASE WHEN r.user_feedback='wrong' THEN 1 ELSE 0 END) AS wrong
               FROM results r JOIN items i ON i.item_id=r.item_id
               WHERE i.seller_name=?""",
            (seller_name,),
        ) or {}
        return {"correct": int(row.get("correct") or 0), "wrong": int(row.get("wrong") or 0)}

    # ---------- 抄底榜数据（super 零件：持续下跌） ----------
    def price_series_by_item(self, days: int = 30) -> dict[str, list[dict]]:
        rows = self._query(
            """SELECT item_id, price, seen_at FROM price_history
               WHERE seen_at >= datetime('now', ?) ORDER BY item_id, seen_at""",
            (f"-{int(days)} days",),
        )
        out: dict[str, list[dict]] = {}
        for r in rows:
            out.setdefault(r["item_id"], []).append(r)
        return out

    # ---------- logs ----------
    def log(self, task_id: int, message: str, level: str = "info") -> None:
        self._execute(
            "INSERT INTO run_logs(task_id,level,message,created_at) VALUES(?,?,?,?)",
            (task_id, level, message, now_iso()),
        )

    def list_logs(self, task_id: int | None = None, limit: int = 100) -> list[dict]:
        if task_id:
            return self._query(
                "SELECT * FROM run_logs WHERE task_id=? ORDER BY id DESC LIMIT ?",
                (task_id, limit),
            )
        return self._query("SELECT * FROM run_logs ORDER BY id DESC LIMIT ?", (limit,))
