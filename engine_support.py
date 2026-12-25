# -*- coding: utf-8 -*-
"""engine 的独立门闸/状态辅助（从 engine.py 拆出，保持原有行为）。"""
from __future__ import annotations

import threading
import time
from typing import Optional

from domain import (
    OUTCOME_AUTH, OUTCOME_ERROR, OUTCOME_EXHAUSTED, OUTCOME_ORDERED,
    OUTCOME_STOPPED, OUTCOME_UNCERTAIN, OUTCOME_VALIDATED, RunOutcome,
)


def route_train_text(target) -> str:
    trains = ",".join(target.trains) if target.trains else "车次按排序"
    return "%s，%s" % (trains, "/".join(target.seats))


def _outcome_status_text(outcome: RunOutcome) -> str:
    if int(getattr(outcome, "observed_hits", 0) or 0) > 0 and outcome.kind == OUTCOME_EXHAUSTED:
        return "观测命中 %d 次（未下单）" % int(outcome.observed_hits or 0)
    return {
        OUTCOME_ORDERED: "已下单",
        OUTCOME_UNCERTAIN: "待核对",
        OUTCOME_VALIDATED: "验证通过",
        OUTCOME_STOPPED: "已停止",
        OUTCOME_AUTH: "登录失效",
        OUTCOME_EXHAUSTED: "达到上限",
        OUTCOME_ERROR: "异常",
    }.get(outcome.kind, outcome.kind)


_NO_HIT_REASON_LABELS = (
    ("not_bookable", "暂不可订/无票"),
    ("missing_secret", "缺少下单凭证"),
    ("excluded_trains", "命中排除车次"),
    ("train_type", "车次类型不符"),
    ("depart_time", "出发时间窗排除"),
    ("arrive_time", "到达时间窗排除"),
    ("seat_or_inventory", "席别/余票不足"),
)


def no_hit_reason_text(report: dict, skip=()) -> str:
    """把候选过滤报告压缩成一行可操作原因，用于未命中状态与日志。"""
    removed = report.get("removed") or {}
    examples = report.get("examples") or {}
    parts = []
    for key, label in _NO_HIT_REASON_LABELS:
        if key in skip:
            continue
        count = int(removed.get(key, 0) or 0)
        if count <= 0:
            continue
        sample = ""
        items = examples.get(key) or []
        if items:
            item = items[0]
            code = str(item.get("train_code") or "").strip()
            if key == "arrive_time":
                clock = str(item.get("arrive_time") or "").strip()
            elif key in ("depart_time", "not_bookable"):
                clock = str(item.get("start_time") or "").strip()
            else:
                clock = ""
            sample = " ".join(part for part in (code, clock) if part)
        suffix = "（如 %s）" % sample if sample else ""
        parts.append("%s %d 趟%s" % (label, count, suffix))
    return "、".join(parts)


class CommitGate:
    """多账号提交闸门。

    stop_on_success=True 时，同一时刻只允许一个账号处于确认占座/等待分配阶段。
    另外，启动时发现的未决订单会登记为 pending recovery，在核对完成前不允许
    任何账号进入确认占座。
    """

    def __init__(self, enabled: bool = True, max_orders: int = 1):
        self.enabled = bool(enabled)
        self.max_orders = max(1, int(max_orders))
        self._lock = threading.Lock()
        self._state = "open" if self.enabled else "disabled"
        self._owner: Optional[str] = None
        self._pending_recoveries: set[str] = set()
        self._ordered = 0

    @property
    def status(self) -> str:
        with self._lock:
            return self._state

    def pending_recovery_count(self) -> int:
        with self._lock:
            return len(self._pending_recoveries)

    def add_pending_recovery(self, key: str) -> None:
        if not self.enabled:
            return
        with self._lock:
            self._pending_recoveries.add(key)

    def remove_pending_recovery(self, key: str) -> None:
        if not self.enabled:
            return
        with self._lock:
            self._pending_recoveries.discard(key)

    def acquire(self, account: str) -> bool:
        if not self.enabled:
            return True
        with self._lock:
            if (
                self._state == "open" and not self._pending_recoveries
                and self._ordered < self.max_orders
            ):
                self._state = "committing"
                self._owner = account
                return True
            return False

    def release(self, account: str) -> None:
        if not self.enabled:
            return
        with self._lock:
            if self._state == "committing" and self._owner == account:
                self._state = "open"
                self._owner = None

    def mark_unknown(self, account: str) -> None:
        if not self.enabled:
            return
        with self._lock:
            if self._state in ("open", "committing", "unknown") and self._owner in (None, account):
                self._state = "unknown"
                self._owner = account

    def mark_ordered(self, account: str) -> None:
        if not self.enabled:
            return
        with self._lock:
            if self._state in ("open", "committing", "unknown") and self._owner in (None, account):
                self._ordered += 1
                if self._ordered >= self.max_orders:
                    self._state = "won"
                    self._owner = account
                else:
                    self._state = "open"
                    self._owner = None

    @property
    def ordered_count(self) -> int:
        with self._lock:
            return self._ordered


class CompositeCommitGate:
    """把组内闸门与全局订单预算闸门组合成一个闸门接口。"""

    def __init__(self, *gates):
        self.gates = [gate for gate in gates if gate is not None]

    @property
    def enabled(self) -> bool:
        return any(gate.enabled for gate in self.gates)

    @property
    def status(self) -> str:
        states = [gate.status for gate in self.gates if gate.enabled]
        for state in ("unknown", "won", "committing"):
            if state in states:
                return state
        return "open" if states else "disabled"

    def pending_recovery_count(self) -> int:
        return sum(gate.pending_recovery_count() for gate in self.gates if gate.enabled)

    def add_pending_recovery(self, key: str) -> None:
        for gate in self.gates:
            if gate.enabled:
                gate.add_pending_recovery(key)

    def remove_pending_recovery(self, key: str) -> None:
        for gate in self.gates:
            if gate.enabled:
                gate.remove_pending_recovery(key)

    def acquire(self, account: str) -> bool:
        acquired = []
        for gate in self.gates:
            if not gate.enabled:
                continue
            if not gate.acquire(account):
                for previous in reversed(acquired):
                    previous.release(account)
                return False
            acquired.append(gate)
        return True

    def release(self, account: str) -> None:
        for gate in self.gates:
            gate.release(account)

    def mark_unknown(self, account: str) -> None:
        for gate in self.gates:
            gate.mark_unknown(account)

    def mark_ordered(self, account: str) -> None:
        for gate in self.gates:
            gate.mark_ordered(account)


class JobStopControl:
    """单账号停止事件 + 组内共享停止事件；set() 仍表示整组停止。"""

    def __init__(self, group_event: threading.Event, job_event: Optional[threading.Event] = None):
        self._group = group_event
        self._job = job_event or threading.Event()

    def set(self) -> None:
        self._group.set()

    def is_set(self) -> bool:
        return self._group.is_set() or self._job.is_set()

    def wait(self, timeout: Optional[float] = None) -> bool:
        if self.is_set():
            return True
        if timeout is None:
            while not self.is_set():
                self._job.wait(0.05)
            return True
        deadline = time.monotonic() + max(0.0, float(timeout))
        while not self.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            self._job.wait(min(0.05, remaining))
        return True

    @property
    def personal_stopped(self) -> bool:
        return self._job.is_set() and not self._group.is_set()


class CriticalTracker:
    def __init__(self):
        self._lock = threading.Lock()
        self._depth = 0

    def enter(self) -> None:
        with self._lock:
            self._depth += 1

    def exit(self) -> None:
        with self._lock:
            self._depth = max(0, self._depth - 1)

    def active(self) -> int:
        with self._lock:
            return self._depth

