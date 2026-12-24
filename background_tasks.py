# -*- coding: utf-8 -*-
"""后台异步任务登记与 watchdog 策略：防旧线程/会话堆积，超时预算随工作量调整。

- 每种任务（preview / checkup / login_check / keepalive）默认最多 1 个在途；
  被 watchdog 判超时的任务先 cancel（置位取消事件并关闭会话），
  但只有工作线程真正退出并调用 task.finish() 后才释放名额 —— 防止越超时越堆积。
- 预览/体检有多站对查询，初始预算按站对数量估算；每收到一次进度事件就续期
  （无进展超时 30 秒），因此合法的慢速多站查询不会被固定 30 秒误杀。
- 登录检查/保活按账号数估算预算，并在账号之间检查取消标志。
"""
from __future__ import annotations

import threading
import time

# 进度心跳：两次进度之间允许的最大静默（毫秒）。单次查询/单站对一般 3~10 秒。
HEARTBEAT_GRACE_MS = 30_000
# 预览/只读体检的初始预算：基础开销 + 每个站对约 6 秒（含 3 秒节流与网络余量）。
ROUTE_BASE_MS = 18_000
ROUTE_STEP_MS = 6_000
ROUTE_BUDGET_CAP_MS = 240_000
# 登录检查/保活：基础开销 + 每个账号约 18 秒，封顶 180 秒。
ACCOUNT_BASE_MS = 12_000
ACCOUNT_STEP_MS = 18_000
ACCOUNT_BUDGET_CAP_MS = 180_000
DEFAULT_LIMITS = {"preview": 1, "checkup": 1, "login_check": 1, "keepalive": 1}


def route_budget_ms(route_count: int) -> int:
    try:
        count = max(1, int(route_count))
    except (TypeError, ValueError):
        count = 1
    return min(ROUTE_BUDGET_CAP_MS, max(HEARTBEAT_GRACE_MS, ROUTE_BASE_MS + count * ROUTE_STEP_MS))


def account_budget_ms(account_count: int) -> int:
    try:
        count = max(1, int(account_count))
    except (TypeError, ValueError):
        count = 1
    return min(ACCOUNT_BUDGET_CAP_MS, max(HEARTBEAT_GRACE_MS, ACCOUNT_BASE_MS + count * ACCOUNT_STEP_MS))


class BackgroundTask:
    def __init__(self, registry, kind: str, generation, label: str = ""):
        self._registry = registry
        self.kind = str(kind)
        self.generation = generation
        self.label = str(label or "")
        self.cancel_event = threading.Event()
        self.started_at = time.monotonic()
        self.last_progress_at = self.started_at
        self.finished_at = None
        self.finished = False
        self._session = None
        self._lock = threading.Lock()

    @property
    def cancelled(self) -> bool:
        return self.cancel_event.is_set()

    def attach_session(self, session) -> None:
        """登记当前会话；若此前已取消（超时/停止），立即关闭以避免后台泄漏。"""
        if session is None:
            return
        with self._lock:
            self._session = session
        if self.cancel_event.is_set():
            self._close_session(session)

    @staticmethod
    def _close_session(session) -> None:
        try:
            close = getattr(session, "close", None)
            if callable(close):
                close()
        except Exception:
            pass

    def heartbeat(self, _detail: str = "") -> None:
        self.last_progress_at = time.monotonic()

    def cancel(self) -> None:
        self.cancel_event.set()
        with self._lock:
            session = self._session
        if session is not None:
            self._close_session(session)

    def finish(self) -> None:
        if self.finished:
            return
        with self._lock:
            session = self._session
            self._session = None
        # worker 的 finally 通常已关闭会话；这里兜底一次（close 幂等）。
        if session is not None:
            self._close_session(session)
        self.finished_at = time.monotonic()
        self.finished = True
        self._registry._discard(self)


class BackgroundTaskRegistry:
    def __init__(self, limits: dict | None = None):
        self._limits = dict(DEFAULT_LIMITS)
        if limits:
            for key, value in limits.items():
                try:
                    self._limits[str(key)] = max(1, int(value))
                except (TypeError, ValueError):
                    continue
        self._lock = threading.Lock()
        self._active: dict[int, BackgroundTask] = {}

    def start(self, kind: str, generation, label: str = ""):
        """占用一个名额并登记任务；达到并发上限时返回 None。"""
        kind = str(kind)
        limit = self._limits.get(kind, 1)
        with self._lock:
            active = [task for task in self._active.values() if task.kind == kind]
            if len(active) >= limit:
                return None
            task = BackgroundTask(self, kind, generation, label)
            self._active[id(task)] = task
            return task

    def active_count(self, kind: str | None = None) -> int:
        with self._lock:
            if kind is None:
                return len(self._active)
            return sum(1 for task in self._active.values() if task.kind == kind)

    def active(self, kind: str | None = None) -> list[BackgroundTask]:
        with self._lock:
            tasks = list(self._active.values())
        if kind is not None:
            tasks = [task for task in tasks if task.kind == kind]
        return tasks

    def cancel(self, kind: str | None = None, generation=None) -> int:
        """取消匹配的后台任务（置位事件 + 关闭会话）；任务仍留在 active 直到 finish。"""
        tasks = self.active(kind)
        if generation is not None:
            tasks = [task for task in tasks if task.generation == generation]
        for task in tasks:
            task.cancel()
        return len(tasks)

    def cancel_all(self) -> int:
        return self.cancel()

    def _discard(self, task: BackgroundTask) -> None:
        with self._lock:
            self._active.pop(id(task), None)

    def snapshot(self) -> list[dict]:
        now = time.monotonic()
        return [
            {
                "kind": task.kind, "generation": task.generation,
                "label": task.label, "cancelled": task.cancelled,
                "age_ms": round((now - task.started_at) * 1000.0, 1),
                "since_progress_ms": round((now - task.last_progress_at) * 1000.0, 1),
            }
            for task in self.active()
        ]
