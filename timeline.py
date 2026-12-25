# -*- coding: utf-8 -*-
"""本地运行时间线：只记录调度与阶段耗时，不采集 Cookie、姓名或订单号。"""
from __future__ import annotations

import logging
import time
from typing import Callable


def _format_value(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return ("%.3f" % value).rstrip("0").rstrip(".")
    if isinstance(value, (tuple, list)):
        return ",".join(str(item) for item in value) or "-"
    text = str(value).replace("\n", " ").replace("\r", " ")
    return text[:160]


class RunTimeline:
    """单账号任务的结构化时间线。

    ``anchor`` 是开售 epoch（秒）。绑定后每条事件同时记录相对开售时刻的偏移，
    便于排查“到底在开售前还是开售后发出了请求”。
    """

    def __init__(
        self,
        log: Callable,
        now_fn: Callable[[], float] = time.time,
        *,
        monotonic: Callable[[], float] = time.monotonic,
        anchor: float | None = None,
        sink: Callable[[dict], None] | None = None,
    ):
        self._log = log
        self._now_fn = now_fn
        self._monotonic = monotonic
        self._started = monotonic()
        self.anchor = anchor
        self._sink = sink
        self.events: list[dict] = []

    def bind_sale_epoch(self, epoch: float | None) -> None:
        self.anchor = epoch

    def mark(self, event: str, *, level: int = logging.INFO, **fields) -> dict:
        elapsed = max(0.0, self._monotonic() - self._started)
        sale_offset = None
        if self.anchor is not None:
            try:
                sale_offset = float(self._now_fn()) - float(self.anchor)
            except Exception:
                sale_offset = None
        record = {
            "event": str(event),
            "level": int(level),
            "elapsed": elapsed,
            "sale_offset": sale_offset,
            "fields": dict(fields),
        }
        self.events.append(record)
        parts = ["event=%s" % event, "elapsed=%.3fs" % elapsed]
        if sale_offset is not None:
            parts.append("sale_offset=%+.3fs" % sale_offset)
        for key in sorted(fields):
            parts.append("%s=%s" % (key, _format_value(fields[key])))
        self._log(level, "[时间线] " + " ".join(parts))
        if self._sink is not None:
            try:
                self._sink(record)
            except Exception:
                # 遥测旁路失败不能影响主流程。
                pass
        return record
