# -*- coding: utf-8 -*-
"""下单状态日志：SQLite 持久化，确认占座后的不确定状态必须先核对。"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

from errors import OrderStateError
from runtime_paths import app_dir

HERE = app_dir()
DEFAULT_DB = os.path.join(HERE, "cache", "state", "orders.db")

PHASE_PREPARING = "PREPARING"
PHASE_SUBMITTED = "SUBMITTED"
PHASE_TOKEN_READY = "TOKEN_READY"
PHASE_CHECKED = "CHECKED"
PHASE_QUEUED = "QUEUED"
PHASE_CONFIRM_SENT = "CONFIRM_SENT"
PHASE_WAIT_ORDER = "WAIT_ORDER"
PHASE_ORDERED = "ORDERED"
PHASE_RETRYABLE_FAILED = "RETRYABLE_FAILED"
PHASE_VALIDATED = "VALIDATED"
PHASE_UNKNOWN = "UNKNOWN"
PHASE_RESOLVED_NO_ORDER = "RESOLVED_NO_ORDER"

TERMINAL_PHASES = frozenset({
    PHASE_ORDERED,
    PHASE_RETRYABLE_FAILED,
    PHASE_VALIDATED,
    PHASE_RESOLVED_NO_ORDER,
})
UNRESOLVED_PHASES = (PHASE_CONFIRM_SENT, PHASE_WAIT_ORDER, PHASE_UNKNOWN)

ALL_PHASES = frozenset({
    PHASE_PREPARING, PHASE_SUBMITTED, PHASE_TOKEN_READY, PHASE_CHECKED,
    PHASE_QUEUED, PHASE_CONFIRM_SENT, PHASE_WAIT_ORDER, PHASE_ORDERED,
    PHASE_RETRYABLE_FAILED, PHASE_VALIDATED, PHASE_UNKNOWN,
    PHASE_RESOLVED_NO_ORDER,
})


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _dump_ids(value: Optional[list[str] | tuple[str, ...]]) -> Optional[str]:
    if value is None:
        return None
    return json.dumps([str(v) for v in value], ensure_ascii=False)


def _load_ids(value: Optional[str]) -> Optional[list[str]]:
    if value is None:
        return None
    try:
        data = json.loads(value)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, list):
        return None
    return [str(v) for v in data]


@dataclass(frozen=True)
class OrderRun:
    id: int
    account: str
    target_key: str
    mode: str
    phase: str
    train_code: str
    seat: str
    order_id: str
    order_ids: tuple[str, ...]
    baseline_ids: Optional[tuple[str, ...]]
    last_error: str
    created_at: str
    updated_at: str


class OrderJournal:
    """线程安全的小型状态库。连接不跨调用共享，避免锁与线程归属问题。"""

    def __init__(self, path: str = DEFAULT_DB):
        self.path = path
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self._lock = threading.RLock()
        with self._lock:
            with self._session() as conn:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=FULL")
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS order_runs (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        account TEXT NOT NULL,
                        target_key TEXT NOT NULL,
                        mode TEXT NOT NULL,
                        phase TEXT NOT NULL,
                        train_code TEXT NOT NULL DEFAULT '',
                        seat TEXT NOT NULL DEFAULT '',
                        order_id TEXT NOT NULL DEFAULT '',
                        order_ids TEXT,
                        baseline_ids TEXT,
                        last_error TEXT NOT NULL DEFAULT '',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_order_runs_lookup "
                    "ON order_runs(account, target_key, id DESC)"
                )

    def _connect(self):
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=10000")
        return conn

    @contextmanager
    def _session(self):
        conn = self._connect()
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    @staticmethod
    def _row(row) -> OrderRun:
        baseline_raw = _load_ids(row["baseline_ids"])
        return OrderRun(
            id=int(row["id"]),
            account=row["account"],
            target_key=row["target_key"],
            mode=row["mode"],
            phase=row["phase"],
            train_code=row["train_code"],
            seat=row["seat"],
            order_id=row["order_id"] or "",
            order_ids=tuple(_load_ids(row["order_ids"]) or []),
            baseline_ids=tuple(baseline_raw) if baseline_raw is not None else None,
            last_error=row["last_error"] or "",
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def create_run(self, account: str, target_key: str, mode: str = "buy",
                   train_code: str = "", seat: str = "") -> int:
        now = _now()
        with self._lock, self._session() as conn:
            cur = conn.execute(
                "INSERT INTO order_runs(account,target_key,mode,phase,train_code,seat,"
                "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                (account, target_key, mode, PHASE_PREPARING, train_code, seat, now, now),
            )
            return int(cur.lastrowid)

    def update(self, run_id: int, phase: str, *, order_id: Optional[str] = None,
               order_ids: Optional[list[str] | tuple[str, ...]] = None,
               baseline_ids: Optional[list[str] | tuple[str, ...]] = None,
               error: Optional[str] = None,
               set_baseline: bool = False) -> OrderRun:
        if phase not in ALL_PHASES:
            raise OrderStateError("未知订单阶段: %s" % phase)
        sets = ["phase = ?", "updated_at = ?"]
        params: list = [phase, _now()]
        if order_id is not None:
            sets.append("order_id = ?")
            params.append(str(order_id))
        if order_ids is not None:
            sets.append("order_ids = ?")
            params.append(_dump_ids(order_ids))
        if set_baseline or baseline_ids is not None:
            sets.append("baseline_ids = ?")
            params.append(_dump_ids(baseline_ids))
        if error is not None:
            sets.append("last_error = ?")
            params.append(str(error))
        params.append(int(run_id))
        with self._lock, self._session() as conn:
            cur = conn.execute(
                "UPDATE order_runs SET %s WHERE id = ?" % ", ".join(sets), params
            )
            if cur.rowcount != 1:
                raise OrderStateError("订单状态记录不存在: %s" % run_id)
            row = conn.execute("SELECT * FROM order_runs WHERE id = ?", (run_id,)).fetchone()
            return self._row(row)

    def get(self, run_id: int) -> Optional[OrderRun]:
        with self._lock, self._session() as conn:
            row = conn.execute("SELECT * FROM order_runs WHERE id = ?", (int(run_id),)).fetchone()
            return self._row(row) if row else None

    def latest_unresolved(self, account: str, target_key: str) -> Optional[OrderRun]:
        marks = ",".join("?" for _ in UNRESOLVED_PHASES)
        with self._lock, self._session() as conn:
            row = conn.execute(
                "SELECT * FROM order_runs WHERE account = ? AND target_key = ? "
                "AND phase IN (%s) ORDER BY id DESC LIMIT 1" % marks,
                (account, target_key, *UNRESOLVED_PHASES),
            ).fetchone()
            return self._row(row) if row else None

    def latest_unresolved_for_account(self, account: str) -> Optional[OrderRun]:
        """账号存在任何待核对订单时都阻断新下单，避免换行程/改偏好绕过。"""
        marks = ",".join("?" for _ in UNRESOLVED_PHASES)
        with self._lock, self._session() as conn:
            row = conn.execute(
                "SELECT * FROM order_runs WHERE account = ? "
                "AND phase IN (%s) ORDER BY id DESC LIMIT 1" % marks,
                (account, *UNRESOLVED_PHASES),
            ).fetchone()
            return self._row(row) if row else None

    def list_runs(self, limit: int = 100) -> list[OrderRun]:
        with self._lock, self._session() as conn:
            rows = conn.execute(
                "SELECT * FROM order_runs ORDER BY id DESC LIMIT ?", (int(limit),)
            ).fetchall()
            return [self._row(row) for row in rows]

    def manual_resolve(self, run_id: int, *, no_order: bool,
                       order_id: str = "") -> OrderRun:
        """人工在 12306 核对后调用：只有明确无单才允许解除阻断。"""
        with self._lock:
            run = self.get(run_id)
            if run is None:
                raise OrderStateError("订单状态记录不存在: %s" % run_id)
            if run.phase not in UNRESOLVED_PHASES:
                raise OrderStateError(
                    "记录 #%s 当前阶段为 %s，不在待核对集合中" % (run_id, run.phase)
                )
            if no_order:
                return self.update(
                    run_id, PHASE_RESOLVED_NO_ORDER,
                    error="人工核对：12306 中无对应订单",
                )
            oid = str(order_id or "").strip()
            if not oid:
                raise OrderStateError("标记为已下单时必须提供订单号")
            return self.update(
                run_id, PHASE_ORDERED, order_id=oid, order_ids=(oid,),
                error="人工核对为已下单",
            )
