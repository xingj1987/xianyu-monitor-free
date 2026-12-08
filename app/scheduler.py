"""调度器：07–23 时段、任务错峰、自适应降频、全局抓取锁（单账号串行）。"""
from __future__ import annotations

import asyncio
import random
from datetime import datetime, timedelta

from . import pipeline
from .db import now_iso

ACTIVE_START_HOUR = 7
ACTIVE_END_HOUR = 23
MAX_INTERVAL_MULTIPLIER = 3.0  # 空结果降频上限倍数


def effective_interval_min(task: dict) -> float:
    base = float(task.get("interval_min") or 120)
    streak = int(task.get("empty_streak") or 0)
    multiplier = min(1.5 ** streak, MAX_INTERVAL_MULTIPLIER)
    return base * multiplier


def next_run_time(task: dict, from_dt: datetime | None = None) -> datetime:
    now = from_dt or datetime.now().astimezone()
    interval = effective_interval_min(task)
    jitter = random.uniform(-0.1, 0.1) * interval
    nxt = now + timedelta(minutes=interval + jitter)
    return nxt


def in_active_window(dt: datetime | None = None) -> bool:
    dt = dt or datetime.now().astimezone()
    return ACTIVE_START_HOUR <= dt.hour < ACTIVE_END_HOUR


def task_due(task: dict, now: datetime | None = None) -> bool:
    now = now or datetime.now().astimezone()
    if not task.get("enabled"):
        return False
    if task.get("state") == "paused":
        return False
    if task.get("state") == "cooldown":
        until = task.get("cooldown_until")
        if until:
            try:
                if datetime.fromisoformat(until) > now:
                    return False
            except ValueError:
                pass
    if not in_active_window(now):
        return False
    nxt = task.get("next_run_at")
    if not nxt:
        # 首次运行：按 offset 错峰，offset 分钟后到期
        created = task.get("created_at") or ""
        try:
            base = datetime.fromisoformat(created)
        except ValueError:
            return True
        return now >= base + timedelta(minutes=int(task.get("offset_min") or 0))
    try:
        return datetime.fromisoformat(nxt) <= now
    except ValueError:
        return True


class Scheduler:
    def __init__(self, db, state_path: str, tick_seconds: int = 30):
        self.db = db
        self.state_path = state_path
        self.tick_seconds = tick_seconds
        self._lock = asyncio.Lock()
        self._stop = asyncio.Event()
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self._stop.set()
        if self._task:
            await self._task

    async def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                await self._tick()
            except Exception as exc:
                self.db.log(0, f"调度器异常：{exc}", "error")
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.tick_seconds)
            except asyncio.TimeoutError:
                pass

    async def _tick(self) -> None:
        now = datetime.now().astimezone()
        for task in self.db.list_tasks():
            if task_due(task, now):
                await self.run_now(task["id"])
                break  # 每 tick 最多跑一个，天然错峰

    async def run_now(self, task_id: int) -> dict:
        async with self._lock:
            task = self.db.get_task(task_id)
            if not task:
                return {"ok": False, "reason": "not_found"}
            result = await pipeline.run_task(self.db, task, self.state_path)
            fresh = self.db.get_task(task_id)
            if fresh and fresh.get("state") != "cooldown":
                nxt = next_run_time(fresh)
                self.db.set_task_runtime(
                    task_id, next_run_at=nxt.isoformat(timespec="seconds")
                )
            return result
