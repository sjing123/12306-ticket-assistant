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


def estimate_sale_date(travel_date, presale_days: int = 15):
    """按 12306 常见的预售期“含当天”口径估算开售日期。

    例如预售期 15 天、乘车日期 2027-01-01：可售首日为 2026-12-18
    （12-18 到 01-01 含首尾共 15 天），即乘车日期往前推 days-1 天。
    """
    days = int(presale_days)
    if days < 1:
        raise ValueError("预售期提前天数至少为 1 天")
    return travel_date - timedelta(days=days - 1)


def sale_start_datetime(target) -> datetime:
    time_text = getattr(target, "sale_time", "") or ""
    if not time_text:
        raise ValueError("开售模式需要填写出发站起售时间")
    date_text = getattr(target, "sale_date", "") or ""
    if not date_text:
        travel = datetime.strptime(target.train_date, "%Y-%m-%d").date()
        days = int(getattr(target, "presale_days", 15) or 15)
        date_text = estimate_sale_date(travel, days).strftime("%Y-%m-%d")
    return parse_china_datetime(date_text, time_text)


def sale_start_epoch(target) -> float:
    return sale_start_datetime(target).timestamp()


def format_china_time(timestamp: float, pattern: str = "%Y-%m-%d %H:%M:%S") -> str:
    return datetime.fromtimestamp(timestamp, tz=CST).strftime(pattern)


class ServerClock:
    """在本机时钟上叠加 12306 HTTP Date 头测得的偏移。

    HTTP Date 只有整秒精度。把服务器时刻看作 ``Date + 0.5s`` 可以把误差中心化；
    多次采样时选用往返时延最低的样本，并记录估算不确定性供时间线日志使用。
    """

    def __init__(self, now_fn=time.time):
        self._now_fn = now_fn
        self.offset = 0.0
        self.synced = False
        self.roundtrip = 0.0
        self.uncertainty = 0.0
        self.samples = ()

    def now(self) -> float:
        return float(self._now_fn()) + self.offset

    def _sample(self, sess) -> dict:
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
        rtt = max(0.0, t1 - t0)
        # Date 被截断到整秒，真实服务器时刻期望在 [Date, Date+1) 的中点。
        offset = server_epoch + 0.5 - (t0 + t1) / 2.0
        return {"offset": offset, "rtt": rtt, "date_epoch": server_epoch}

    def sync(self, sess, samples: int = 1) -> float:
        count = max(1, int(samples))
        measured = []
        first_error = None
        for _ in range(count):
            try:
                measured.append(self._sample(sess))
            except Exception as exc:
                if first_error is None:
                    first_error = exc
                break
        if not measured:
            raise first_error or RuntimeError("校准服务器时间失败：没有有效样本")
        best = min(measured, key=lambda item: item["rtt"])
        self.offset = best["offset"]
        self.roundtrip = best["rtt"]
        # 往返不对称最多贡献 RTT/2，Date 整秒截断最多贡献 0.5 秒。
        self.uncertainty = self.roundtrip / 2.0 + 0.5
        self.samples = tuple(measured)
        self.synced = True
        return self.offset
