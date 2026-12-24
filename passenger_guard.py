# -*- coding: utf-8 -*-
"""同行人防重复购票护栏：出行时段解析、启动前冲突检测与运行期跨任务闸门。

设计边界：
- 只按「乘车人姓名（字符串）+ 日期 + 出行时段是否重叠」做保守判断；同名不同人可能误报，
  因此启动前只提示并由用户决定是否继续，不强制拆分任务。
- 同一完整行程（TripTarget 完全相同）的多账号竞速由组内 CommitGate 负责，不在这里重复提示。
- 运行期闸门只覆盖真正会下单的模式（buy / sale）；watch / observe 只读，不占位。
"""
from __future__ import annotations

import datetime
import threading
from typing import Iterable, Optional

from domain import MODE_BUY, MODE_SALE, OUTCOME_ORDERED, OUTCOME_UNCERTAIN

ORDER_CAPABLE_MODES = (MODE_BUY, MODE_SALE)


def _date_ordinal(value) -> Optional[int]:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.date.fromisoformat(text).toordinal()
    except ValueError:
        return None


def _clock_minutes(value) -> Optional[int]:
    """把 'HH:MM' 解析成分钟；时允许超过 24（用于跨天 duration）。"""
    text = str(value or "").strip()
    if not text or ":" not in text:
        return None
    hour_text, minute_text = text.split(":", 1)
    try:
        hour, minute = int(hour_text), int(minute_text)
    except ValueError:
        return None
    if hour < 0 or minute < 0 or minute > 59:
        return None
    return hour * 60 + minute


def journey_interval(
    train_date, start_time="", arrive_time="", duration=""
) -> Optional[tuple[int, int]]:
    """返回 (出发绝对分钟, 到达绝对分钟)，跨天用日期序号展开；无法解析返回 None。"""
    day = _date_ordinal(train_date)
    start = _clock_minutes(start_time)
    if day is None or start is None:
        return None
    duration_min = _clock_minutes(duration)
    if duration_min is not None and duration_min > 0:
        end = start + duration_min
    else:
        arrive = _clock_minutes(arrive_time)
        if arrive is None:
            return None
        end = arrive if arrive > start else arrive + 24 * 60
    return (day * 1440 + start, day * 1440 + end)


def journey_interval_from_ticket(train_date, hit: dict) -> Optional[tuple[int, int]]:
    hit = hit or {}
    return journey_interval(
        train_date,
        hit.get("start_time", ""),
        hit.get("arrive_time", ""),
        hit.get("duration", ""),
    )


def journey_interval_from_outcome(outcome) -> Optional[tuple[int, int]]:
    if outcome is None:
        return None
    return journey_interval(
        getattr(outcome, "travel_date", ""),
        getattr(outcome, "depart_time", ""),
        getattr(outcome, "arrive_time", ""),
        getattr(outcome, "duration", ""),
    )


def _intervals_overlap(a: Optional[tuple[int, int]], b: Optional[tuple[int, int]]) -> bool:
    """半开区间重叠；任一方未知（None）时按可能重叠处理。"""
    if a is None or b is None:
        return True
    return a[0] < b[1] and b[0] < a[1]


def target_window_interval(target) -> Optional[tuple[int, int]]:
    """按筛选时间窗估计该行程可能占用的时段（用于启动前粗筛与成功后的联动停止）。"""
    day = _date_ordinal(getattr(target, "train_date", ""))
    if day is None:
        return None
    dep = [
        value for value in (
            _clock_minutes(getattr(target, "depart_from", "")),
            _clock_minutes(getattr(target, "depart_to", "")),
        ) if value is not None
    ]
    arr = [
        value for value in (
            _clock_minutes(getattr(target, "arrive_from", "")),
            _clock_minutes(getattr(target, "arrive_to", "")),
        ) if value is not None
    ]
    start_clock = min(dep) if dep else 0
    end_clock = max(arr) if arr else 23 * 60 + 59
    start = day * 1440 + start_clock
    end = day * 1440 + end_clock + 1
    if end <= start:
        end += 24 * 60
    return (start, end)


def _passengers(target) -> frozenset[str]:
    return frozenset(
        str(name).strip()
        for name in (getattr(target, "passengers", ()) or ())
        if str(name).strip()
    )


def find_startup_conflicts(jobs: Iterable) -> list[dict]:
    """启动前检测：同一乘车人同一天、可能时间重叠的下单任务对。

    完全相同的 TripTarget 由同一 Competition 的组内提交闸门保护，这里不重复提示。
    """
    items = [
        job for job in (jobs or ())
        if getattr(job, "mode", None) in ORDER_CAPABLE_MODES and _passengers(job.target)
    ]
    conflicts: list[dict] = []
    for index, first in enumerate(items):
        for second in items[index + 1:]:
            if first.account_name == second.account_name:
                continue
            if first.target == second.target:
                continue
            shared = _passengers(first.target) & _passengers(second.target)
            if not shared:
                continue
            date_a = str(getattr(first.target, "train_date", "") or "").strip()
            date_b = str(getattr(second.target, "train_date", "") or "").strip()
            if not date_a or date_a != date_b:
                continue
            trains_a = {str(code).strip().upper() for code in (first.target.trains or ()) if str(code).strip()}
            trains_b = {str(code).strip().upper() for code in (second.target.trains or ()) if str(code).strip()}
            shared_trains = sorted(trains_a & trains_b)
            window_a = target_window_interval(first.target)
            window_b = target_window_interval(second.target)
            time_overlap = _intervals_overlap(window_a, window_b)
            if not shared_trains and not time_overlap:
                continue
            conflicts.append({
                "passengers": sorted(shared),
                "date": date_a,
                "a": first,
                "b": second,
                "shared_trains": shared_trains,
                "time_overlap": time_overlap,
            })
    return conflicts


def find_conflicting_jobs(jobs: Iterable, source_job, outcome) -> list:
    """给定一个已下单/待核对任务，返回需要联动停止的其他下单任务。"""
    if outcome is None or getattr(outcome, "kind", None) not in (OUTCOME_ORDERED, OUTCOME_UNCERTAIN):
        return []
    source_passengers = _passengers(source_job.target)
    if not source_passengers:
        return []
    source_date = str(
        getattr(outcome, "travel_date", "") or getattr(source_job.target, "train_date", "") or ""
    ).strip()
    source_interval = journey_interval_from_outcome(outcome)
    conflicting = []
    for job in jobs or ():
        if job.job_id == source_job.job_id:
            continue
        if getattr(job, "mode", None) not in ORDER_CAPABLE_MODES:
            continue
        if not (source_passengers & _passengers(job.target)):
            continue
        other_date = str(getattr(job.target, "train_date", "") or "").strip()
        other_interval = target_window_interval(job.target)
        if source_interval is not None and other_interval is not None:
            if not _intervals_overlap(source_interval, other_interval):
                continue
        elif source_date != other_date:
            # 时段未知时只在同一天内保守拦截，避免影响其他日期的正常行程。
            continue
        conflicting.append(job)
    return conflicting


class PassengerConflictGuard:
    """跨行程组的运行期同行人闸门。

    - 任务命中后、进入下单链路前 claim()：同一乘车人同一时段只允许一个任务处于
      committing（正在确认）；其他重叠任务得到 busy，稍后重试。
    - 一旦某任务 ordered/unknown，其占用保留；其他重叠任务 claim() 得到 blocked，
      应立即结束（由上层联动停止其余任务）。
    - 重试/明确失败调用 release() 释放临时占用。
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._claims: dict[str, dict] = {}

    @staticmethod
    def _overlaps(claim: dict, passengers: frozenset[str], interval, date: str) -> bool:
        shared = claim.get("passengers", frozenset()) & passengers
        if not shared:
            return False
        if claim.get("interval") is not None and interval is not None:
            return _intervals_overlap(claim["interval"], interval)
        return str(claim.get("date") or "") == str(date or "")

    def claim(self, account: str, passengers, train_date, hit: dict) -> tuple[str, str]:
        names = frozenset(str(name).strip() for name in (passengers or ()) if str(name).strip())
        if not names:
            return ("ok", "")
        date = str(train_date or "").strip()
        interval = journey_interval_from_ticket(date, hit)
        train_code = str((hit or {}).get("train_code") or "").strip()
        with self._lock:
            existing = self._claims.get(account)
            if existing is not None and existing.get("state") in ("ordered", "unknown"):
                return ("blocked", "本账号任务已有成功或待核对订单，不再重复提交")
            for other, item in self._claims.items():
                if other == account:
                    continue
                if not self._overlaps(item, names, interval, date):
                    continue
                if item.get("state") == "ordered":
                    shared = "、".join(sorted(item["passengers"] & names))
                    return (
                        "blocked",
                        "同行人「%s」已由账号「%s」成功购票（车次 %s），本任务联动停止"
                        % (shared, other, item.get("train_code") or "—"),
                    )
                if item.get("state") == "unknown":
                    shared = "、".join(sorted(item["passengers"] & names))
                    return (
                        "blocked",
                        "同行人「%s」在账号「%s」的订单待核对，为避免重复本任务联动停止"
                        % (shared, other),
                    )
            for other, item in self._claims.items():
                if other == account:
                    continue
                if not self._overlaps(item, names, interval, date):
                    continue
                if item.get("state") == "committing":
                    shared = "、".join(sorted(item["passengers"] & names))
                    return (
                        "busy",
                        "账号「%s」正在确认与同行人「%s」时间重叠的车次，本任务暂不提交"
                        % (other, shared),
                    )
            self._claims[account] = {
                "passengers": names,
                "date": date,
                "interval": interval,
                "state": "committing",
                "train_code": train_code,
            }
            return ("ok", "")

    def mark_ordered(self, account: str) -> bool:
        with self._lock:
            claim = self._claims.get(account)
            if claim is None:
                return False
            claim["state"] = "ordered"
            return True

    def mark_unknown(self, account: str) -> bool:
        with self._lock:
            claim = self._claims.get(account)
            if claim is None:
                return False
            claim["state"] = "unknown"
            return True

    def remember_existing(
        self, account: str, passengers, train_date, state: str = "ordered",
        train_code: str = "",
    ) -> None:
        """恢复历史订单等无当前 hit 的场景：时段未知，按同日同名保守占用。"""
        names = frozenset(str(name).strip() for name in (passengers or ()) if str(name).strip())
        if not names or state not in ("ordered", "unknown"):
            return
        with self._lock:
            self._claims[account] = {
                "passengers": names,
                "date": str(train_date or "").strip(),
                "interval": None,
                "state": state,
                "train_code": str(train_code or "").strip(),
            }

    def release(self, account: str) -> bool:
        with self._lock:
            claim = self._claims.get(account)
            if claim is not None and claim.get("state") == "committing":
                del self._claims[account]
                return True
            return False

    def state_of(self, account: str) -> Optional[str]:
        with self._lock:
            claim = self._claims.get(account)
            return None if claim is None else str(claim.get("state"))
