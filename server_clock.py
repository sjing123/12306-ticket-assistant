# -*- coding: utf-8 -*-
"""北京时间与服务器时钟校准，供开售模式计算待命/冲刺时刻。"""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

CST = timezone(timedelta(hours=8), name="Asia/Shanghai")
CLOCK_SYNC_URL = "https://kyfw.12306.cn/otn/leftTicket/init"


def parse_china_datetime(date_text: str, time_text: str) -> datetime:
    date_part = str(date_text or "").strip()
    time_part = str(time_text or "").strip()
    if time_part.count(":") == 1:
        time_part += ":00"
    try:
        naive = datetime.strptime("%s %s" % (date_part, time_part), "%Y-%m-%d %H:%M:%S")
    except ValueError as exc:
        raise ValueError("开售日期应为 YYYY-MM-DD，开售时间应为 HH:MM 或 HH:MM:SS") from exc
    return naive.replace(tzinfo=CST)


def sale_start_datetime(target) -> datetime:
    time_text = getattr(target, "sale_time", "") or ""
    if not time_text:
        raise ValueError("开售模式需要填写出发站起售时间")
    date_text = getattr(target, "sale_date", "") or ""
    if not date_text:
        travel = datetime.strptime(target.train_date, "%Y-%m-%d").date()
        days = int(getattr(target, "presale_days", 15) or 15)
        date_text = (travel - timedelta(days=days)).strftime("%Y-%m-%d")
    return parse_china_datetime(date_text, time_text)


def sale_start_epoch(target) -> float:
    return sale_start_datetime(target).timestamp()


def format_china_time(timestamp: float, pattern: str = "%Y-%m-%d %H:%M:%S") -> str:
    return datetime.fromtimestamp(timestamp, tz=CST).strftime(pattern)


class ServerClock:
    """在本机时钟上叠加 12306 HTTP Date 头测得的偏移。"""

    def __init__(self, now_fn=time.time):
        self._now_fn = now_fn
        self.offset = 0.0
        self.synced = False
        self.roundtrip = 0.0

    def now(self) -> float:
        return float(self._now_fn()) + self.offset

    def sync(self, sess) -> float:
        t0 = float(self._now_fn())
        resp = sess.get(CLOCK_SYNC_URL, priority="background")
        t1 = float(self._now_fn())
        status = int(getattr(resp, "status_code", 0) or 0)
        if status >= 400:
            raise RuntimeError("校准服务器时间失败：HTTP %s" % status)
        raw = (getattr(resp, "headers", {}) or {}).get("Date")
        if not raw:
            raise RuntimeError("校准服务器时间失败：响应缺少 Date 头")
        server_dt = parsedate_to_datetime(raw)
        if server_dt.tzinfo is None:
            server_dt = server_dt.replace(tzinfo=timezone.utc)
        server_epoch = server_dt.timestamp()
        self.roundtrip = max(0.0, t1 - t0)
        # Date 头只有秒级精度，以请求中点作为服务器时间的对应时刻。
        self.offset = server_epoch - (t0 + t1) / 2.0
        self.synced = True
        return self.offset
