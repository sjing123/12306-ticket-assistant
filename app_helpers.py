# -*- coding: utf-8 -*-
"""纯函数辅助：标签生成、时间/提前量提示、开售窗口换算与展示格式化。"""
from __future__ import annotations

import json
import os
import re
import time

from runtime_paths import app_dir

HERE = app_dir()
SALE_SHORT_LEAD_SECONDS = 90.0
CLOCK_RE = re.compile(r"^\d{1,2}:\d{2}$")


def build_experiment_tag(target, sale_date: str, sale_time: str, observe_only: bool = False) -> str:
    """按“月日-时分-出发站-席别-模式”自动生成实验标签，便于报表分组。"""
    date_text = str(sale_date or "").strip()
    mmdd = date_text[5:10].replace("-", "") if len(date_text) >= 10 else date_text.replace("-", "")
    time_text = str(sale_time or "").strip().replace(":", "")
    hhmm = time_text[:4]
    station = str(getattr(target, "from_station", "") or "出发站").replace(" ", "")
    seats = [str(item).strip() for item in (getattr(target, "seats", ()) or ()) if str(item).strip()]
    if not seats:
        seat_text = "未选席别"
    elif len(seats) == 1:
        seat_text = seats[0]
    else:
        seat_text = "+".join(seats[:2]) + ("等" if len(seats) > 2 else "")
    mode_text = "观测" if observe_only else "真实"
    parts = [part for part in (mmdd, hhmm, station, seat_text, mode_text) if part]
    return "-".join(parts)[:60]


def recent_experiment_tags(limit: int = 20, path: str | None = None) -> list[str]:
    """读取最近运行 summary 中用过的可读实验标签（过滤旧版单字母标签）。"""
    runs_path = path or os.path.join(HERE, "cache", "telemetry", "runs.jsonl")
    tags: list[str] = []
    try:
        with open(runs_path, "r", encoding="utf-8") as fh:
            lines = fh.readlines()[-200:]
    except OSError:
        return tags
    for line in reversed(lines):
        try:
            row = json.loads(line)
        except (ValueError, TypeError):
            continue
        tag = " ".join(str(row.get("experiment_tag") or "").split())[:60]
        if len(tag) < 3 or tag in tags:
            continue
        tags.append(tag)
        if len(tags) >= max(1, int(limit)):
            break
    return tags


def _valid_clock(value: str) -> str | None:
    text = str(value or "").strip()
    if not CLOCK_RE.match(text):
        return None
    hour, minute = (int(part) for part in text.split(":", 1))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return "%02d:%02d" % (hour, minute)


def _format_age_text(seconds: float) -> str:
    total = int(max(0.0, seconds))
    if total < 60:
        return "%d 秒" % total
    minutes, _ = divmod(total, 60)
    if minutes < 60:
        return "%d 分钟" % minutes
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return "%d 小时 %d 分钟" % (hours, minutes)
    days, hours = divmod(hours, 24)
    return "%d 天 %d 小时" % (days, hours)


def _sale_expired_notice(sale_dt, now=None) -> str:
    """开售时刻已过去时返回醒目的警告文案；尚未开售返回空串。"""
    current = time.time() if now is None else float(now)
    age = current - sale_dt.timestamp()
    if age <= 0:
        return ""
    return (
        "⚠ 开售时间已过：按当前填写的开售日期/时间，该车已于 %s 开售（已过去约 %s）。\n"
        "如果这不是本意，请核对 12306 官方公布的开售日期后再开始；继续将不会执行完整的"
        "开售前预热与到点冲刺，只能按已开售后的剩余冲刺/常规监控查票。"
        % (sale_dt.strftime("%Y-%m-%d %H:%M:%S"), _format_age_text(age))
    )


def _sale_short_lead_notice(sale_dt, now=None) -> str:
    """距开售不足 90 秒时返回提醒文案；已开售或时间充足返回空串。"""
    current = time.time() if now is None else float(now)
    remaining = sale_dt.timestamp() - current
    if remaining <= 0 or remaining >= SALE_SHORT_LEAD_SECONDS:
        return ""
    return (
        "⚠ 距离开售仅剩约 %d 秒，可能来不及完成精确校时、开售预热和边界连接准备；"
        "建议至少提前 2–3 分钟启动。"
        % max(1, int(round(remaining)))
    )


def sale_mode_banner_text(observe_only: bool, *, show_observe_hint: bool = True) -> str:
    """开售弹窗顶部的模式提示，真实下单用醒目警示，观测用安全说明。"""
    if observe_only:
        return "✓ 当前为【只读观测】：只记录命中与轨迹，不下单、不占座、不消耗退票次数；适合实验。"
    if not show_observe_hint:
        return "⚠ 当前为【真实开售抢票】：命中后会提交订单并占用席位（30 分钟内需付款）。"
    return (
        "⚠ 当前为【真实开售抢票】：命中后会提交订单并占用席位（30 分钟内需付款）；"
        "仅做实验请先勾选上方“只读观测”。"
    )


def _exact_window(target: str, tolerance_minutes: int):
    """把目标时刻和容差换算成闭区间时间窗，供后端统一筛选。"""
    value = _valid_clock(target)
    if value is None:
        raise ValueError("目标时刻格式应为 HH:MM")
    tolerance = max(0, min(180, int(tolerance_minutes)))
    hour, minute = (int(part) for part in value.split(":", 1))
    center = hour * 60 + minute
    low = max(0, center - tolerance)
    high = min(23 * 60 + 59, center + tolerance)
    return "%02d:%02d" % divmod(low, 60), "%02d:%02d" % divmod(high, 60)


def _split_train_codes(text: str) -> list[str]:
    out: list[str] = []
    for item in re.split(r"[,，;\s]+", str(text or "").strip()):
        code = item.strip().upper()
        if code and code not in out:
            out.append(code)
    return out


def _target_binding_summary(snapshot: dict) -> str:
    if not isinstance(snapshot, dict):
        return "行程配置无效"
    frm = str(snapshot.get("from_station") or "?").strip() or "?"
    to = str(snapshot.get("to_station") or "?").strip() or "?"
    date_text = str(snapshot.get("train_date") or "日期未填").strip()
    parts = ["%s→%s" % (frm, to), date_text]
    passengers = snapshot.get("selected_passengers")
    if isinstance(passengers, list) and passengers:
        parts.append("%d人" % len(passengers))
    seats = snapshot.get("seats")
    if isinstance(seats, list) and seats:
        seat_text = "/".join(str(seat) for seat in seats[:2])
        if len(seats) > 2:
            seat_text += "…"
        parts.append(seat_text)
    return " ".join(parts)


def _format_wait(seconds: float) -> str:
    total = int(max(0, seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return "%d小时%02d分%02d秒" % (hours, minutes, secs)
    if minutes:
        return "%d分%02d秒" % (minutes, secs)
    return "%d秒" % secs
