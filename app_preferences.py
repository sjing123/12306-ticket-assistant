# -*- coding: utf-8 -*-
"""UI 偏好读写与目标构建（从 app.py 拆出，保持原有行为）。"""
from __future__ import annotations

import datetime
import json
import os
import tempfile

from app_helpers import _exact_window, _split_train_codes, _valid_clock
from domain import (
    MODE_BUY, MODE_SALE, MODE_VALIDATE, SEAT_CHOICES, STANDARD_SALE_MIN_INTERVAL,
    SUCCESS_STOP_ALL, SUCCESS_STOP_GROUP, SUCCESS_STOP_NONE, SUCCESS_STOP_POLICIES,
    TRAIN_SORT_CODES, TRAIN_SORT_LABELS, TRAIN_TYPE_CODES, TURBO_SALE_DEFAULT_INTERVAL,
    TURBO_SALE_MIN_INTERVAL, TripTarget,
)
from runtime_paths import app_dir
from profile_config import IS_PUBLIC
from station import code_of
from station_rules import station_choices
from settings import read_station_aliases_config

HERE = app_dir()
CONFIG_FILE = os.path.join(HERE, "config.yaml")
PREF_FILE = os.path.join(HERE, "cache", "ui_preferences.json")
# 偏好结构版本：v2 = 极速开售默认关闭、开售冲刺窗口默认 30 秒。
PREFS_VERSION = 2

STATION_ALIAS_RULES = read_station_aliases_config(CONFIG_FILE)


SORT_LABEL_TO_CODE = {label: code for code, label in TRAIN_SORT_LABELS.items()}


TOLERANCE_OPTIONS = (
    ("精确到分钟（±0）", 0),
    ("前后 ±5 分钟", 5),
    ("前后 ±10 分钟", 10),
    ("前后 ±15 分钟", 15),
    ("前后 ±30 分钟", 30),
    ("前后 ±45 分钟", 45),
    ("前后 ±60 分钟", 60),
)


TOLERANCE_LABELS = {minutes: label for label, minutes in TOLERANCE_OPTIONS}


SUCCESS_POLICY_LABELS = {
    SUCCESS_STOP_GROUP: "同行程内成功停止",
    SUCCESS_STOP_ALL: "任一成功即停止全部",
    SUCCESS_STOP_NONE: "不自动停止",
}


SUCCESS_POLICY_CODES = {label: code for code, label in SUCCESS_POLICY_LABELS.items()}


def default_preferences() -> dict:
    return {
        "prefs_version": PREFS_VERSION,
        "from_station": "北京南",
        "to_station": "上海虹桥",
        "train_date": (datetime.date.today() + datetime.timedelta(days=7)).strftime("%Y-%m-%d"),
        "trains": "",
        "exclude_trains": "",
        "seats": ["二等座"],
        "depart_from": "00:00",
        "depart_to": "23:59",
        "arrive_from": "00:00",
        "arrive_to": "23:59",
        "train_types": list(TRAIN_TYPE_CODES),
        "sort_by": "departure_asc",
        "time_mode": "exact",
        "depart_enabled": True,
        "arrive_enabled": True,
        "depart_at": "07:00",
        "arrive_at": "08:00",
        "depart_tolerance": 15,
        "arrive_tolerance": 15,
        "interval": "4",
        "stop_on_success": True,
        "success_policy": SUCCESS_STOP_GROUP,
        "max_orders": 0,
        "sale_time": "08:00",
        "presale_days": 15,
        "sale_lead_seconds": 20,
        "sale_window_seconds": 30,
        "post_window_fast_seconds": 0,
        "post_window_interval": 2.0,
        "turbo_sale": False,
        # 开售前保活/预检：公开版默认关闭（由用户在界面勾选开启）；个人版沿用原有保活，默认开启。
        "presale_keepalive": not IS_PUBLIC,
        "sale_interval": STANDARD_SALE_MIN_INTERVAL,
        "account_targets": {},
    }


def load_ui_preferences(path: str = PREF_FILE) -> dict:
    prefs = default_preferences()
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError, TypeError):
        return prefs
    if not isinstance(raw, dict):
        return prefs
    raw_version = raw.get("prefs_version")
    legacy = not (
        isinstance(raw_version, int)
        and not isinstance(raw_version, bool)
        and raw_version >= PREFS_VERSION
    )
    for key in ("from_station", "to_station", "trains", "exclude_trains"):
        if isinstance(raw.get(key), str):
            prefs[key] = raw[key].strip()
    date_text = raw.get("train_date")
    if isinstance(date_text, str):
        try:
            parsed = datetime.datetime.strptime(date_text, "%Y-%m-%d").date()
            if parsed >= datetime.date.today():
                prefs["train_date"] = date_text
        except ValueError:
            pass
    seats = []
    if isinstance(raw.get("seats"), list):
        for seat in raw["seats"]:
            if seat in SEAT_CHOICES and seat not in seats:
                seats.append(seat)
    if seats:
        prefs["seats"] = seats
    for low_key, high_key in (("depart_from", "depart_to"), ("arrive_from", "arrive_to")):
        low = _valid_clock(raw.get(low_key, ""))
        high = _valid_clock(raw.get(high_key, ""))
        if low and high and low <= high:
            prefs[low_key], prefs[high_key] = low, high
    if raw.get("time_mode") in ("exact", "range"):
        prefs["time_mode"] = raw["time_mode"]
    elif any(key in raw for key in ("depart_from", "depart_to", "arrive_from", "arrive_to")):
        # 旧版只有时间段字段：未限制的全天迁移为“具体时刻但未启用”，
        # 自定义过时间段的则保留原来的范围筛选行为。
        full_day = (
            prefs["depart_from"] == "00:00" and prefs["depart_to"] == "23:59"
            and prefs["arrive_from"] == "00:00" and prefs["arrive_to"] == "23:59"
        )
        prefs["time_mode"] = "exact" if full_day else "range"
    for key in ("depart_at", "arrive_at"):
        value = _valid_clock(raw.get(key, ""))
        if value:
            prefs[key] = value
    for key in ("depart_enabled", "arrive_enabled"):
        if isinstance(raw.get(key), bool):
            prefs[key] = raw[key]
    for key in ("depart_tolerance", "arrive_tolerance"):
        value = raw.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value in TOLERANCE_LABELS:
            prefs[key] = value
    types = []
    if isinstance(raw.get("train_types"), list):
        for item in raw["train_types"]:
            if item in TRAIN_TYPE_CODES and item not in types:
                types.append(item)
    if types:
        prefs["train_types"] = types
    if raw.get("sort_by") in TRAIN_SORT_CODES:
        prefs["sort_by"] = raw["sort_by"]
    try:
        interval = float(raw.get("interval", prefs["interval"]))
        if 3.0 <= interval <= 3600.0:
            prefs["interval"] = ("%g" % interval)
    except (TypeError, ValueError):
        pass
    if isinstance(raw.get("stop_on_success"), bool):
        prefs["stop_on_success"] = raw["stop_on_success"]
    policy = raw.get("success_policy")
    if policy in SUCCESS_STOP_POLICIES:
        prefs["success_policy"] = policy
    elif raw.get("stop_on_success") is False:
        prefs["success_policy"] = SUCCESS_STOP_NONE
    prefs["stop_on_success"] = prefs["success_policy"] != SUCCESS_STOP_NONE
    max_orders = raw.get("max_orders")
    if isinstance(max_orders, int) and not isinstance(max_orders, bool) and 0 <= max_orders <= 999:
        prefs["max_orders"] = max_orders
    sale_time = _valid_clock(raw.get("sale_time", ""))
    if sale_time:
        prefs["sale_time"] = sale_time
    presale_days = raw.get("presale_days")
    if isinstance(presale_days, int) and not isinstance(presale_days, bool) and 1 <= presale_days <= 60:
        prefs["presale_days"] = presale_days
    for key, minimum, maximum in (
        ("sale_lead_seconds", 0, 600),
        ("sale_window_seconds", 10, 1800),
        ("post_window_fast_seconds", 0, 600),
        ("post_window_interval", 0.5, 30),
    ):
        value = raw.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and minimum <= value <= maximum:
            prefs[key] = float(value)
    # 极速开售（无限制模式）默认关闭：旧版偏好没有 turbo_sale 键时迁移为标准节奏并沿用标准下限；
    # 只要 turbo_sale 是布尔值，就按该模式校验并保留用户显式保存的 sale_interval。
    if isinstance(raw.get("turbo_sale"), bool):
        prefs["turbo_sale"] = raw["turbo_sale"]
        sale_min = TURBO_SALE_MIN_INTERVAL if prefs["turbo_sale"] else STANDARD_SALE_MIN_INTERVAL
        prefs["sale_interval"] = (
            TURBO_SALE_DEFAULT_INTERVAL if prefs["turbo_sale"] else STANDARD_SALE_MIN_INTERVAL
        )
        sale_interval = raw.get("sale_interval")
        if (
            isinstance(sale_interval, (int, float))
            and not isinstance(sale_interval, bool)
            and sale_min <= sale_interval <= 30.0
        ):
            prefs["sale_interval"] = float(sale_interval)
    else:
        prefs["turbo_sale"] = False
        prefs["sale_interval"] = STANDARD_SALE_MIN_INTERVAL
        sale_interval = raw.get("sale_interval")
        if (
            isinstance(sale_interval, (int, float))
            and not isinstance(sale_interval, bool)
            and STANDARD_SALE_MIN_INTERVAL <= sale_interval <= 30.0
        ):
            prefs["sale_interval"] = float(sale_interval)
    if isinstance(raw.get("presale_keepalive"), bool):
        prefs["presale_keepalive"] = raw["presale_keepalive"]
    account_targets = raw.get("account_targets")
    if isinstance(account_targets, dict):
        prefs["account_targets"] = {
            str(name): dict(snapshot)
            for name, snapshot in account_targets.items()
            if isinstance(name, str) and name and isinstance(snapshot, dict)
        }
    prefs["prefs_version"] = PREFS_VERSION
    if legacy:
        # 旧版偏好文件没有结构版本号：一次性迁移到新默认（极速关闭、冲刺 30 秒、标准间隔）。
        # 旧版进程退出时可能把旧偏好重新写回（同样没有版本号），下次启动仍会按此迁移。
        prefs["turbo_sale"] = False
        prefs["sale_interval"] = STANDARD_SALE_MIN_INTERVAL
        prefs["sale_window_seconds"] = 30.0
    return prefs


def save_ui_preferences(data: dict, path: str = PREF_FILE) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    payload = dict(data)
    payload["prefs_version"] = PREFS_VERSION
    fd, temp_path = tempfile.mkstemp(prefix=".ui-prefs-", suffix=".tmp", dir=os.path.dirname(os.path.abspath(path)))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        os.replace(temp_path, path)
    finally:
        if os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                pass


def _build_target(snapshot: dict, stations: dict, mode: str, alias_rules=None):
    """从界面或账号绑定快照构建 TripTarget；不直接依赖 Tk 控件。"""
    if not isinstance(snapshot, dict):
        raise ValueError("行程配置格式无效")
    frm = str(snapshot.get("from_station") or "").strip()
    to = str(snapshot.get("to_station") or "").strip()
    date_text = str(snapshot.get("train_date") or "").strip()
    if not frm or not to:
        raise ValueError("请填写出发站和到达站")
    rules = alias_rules or STATION_ALIAS_RULES
    try:
        from_options = station_choices(
            frm, "departure", rules, lambda name: code_of(name, stations)
        )
        to_options = station_choices(
            to, "arrival", rules, lambda name: code_of(name, stations)
        )
    except KeyError as exc:
        raise ValueError(str(exc))
    from_code = from_options[0][1]
    to_code = to_options[0][1]
    if from_code == to_code:
        raise ValueError("出发站与到达站相同")
    try:
        travel_date = datetime.datetime.strptime(date_text, "%Y-%m-%d").date()
    except ValueError:
        raise ValueError("日期格式应为 YYYY-MM-DD")
    if travel_date < datetime.date.today():
        raise ValueError("乘车日期早于今天")

    seats: list[str] = []
    raw_seats = snapshot.get("seats")
    if isinstance(raw_seats, list):
        for seat in raw_seats:
            if seat in SEAT_CHOICES and seat not in seats:
                seats.append(seat)
    if not seats:
        raise ValueError("请添加至少一个席别，并调整优先级")

    trains = tuple(_split_train_codes(snapshot.get("trains", "")))
    exclude_trains = tuple(_split_train_codes(snapshot.get("exclude_trains", "")))
    overlap = sorted(set(trains) & set(exclude_trains))
    if overlap:
        raise ValueError("车次同时出现在优先与排除列表：%s" % "、".join(overlap))

    raw_types = snapshot.get("train_types")
    selected_types = (
        {item for item in raw_types if isinstance(item, str)}
        if isinstance(raw_types, list) else set()
    )
    train_types = tuple(code for code in TRAIN_TYPE_CODES if code in selected_types)
    if not train_types:
        raise ValueError("至少勾选一种车次类型")

    sort_by = snapshot.get("sort_by", "departure_asc")
    if not isinstance(sort_by, str) or sort_by not in TRAIN_SORT_CODES:
        sort_label = snapshot.get("sort_label", "")
        sort_by = SORT_LABEL_TO_CODE.get(sort_label, "departure_asc") if isinstance(sort_label, str) else "departure_asc"

    time_mode = snapshot.get("time_mode", "exact")
    if time_mode == "exact":
        def tolerance(key: str, label: str) -> int:
            value = snapshot.get(key, 15)
            if isinstance(value, bool) or not isinstance(value, int) or value not in TOLERANCE_LABELS:
                raise ValueError("%s时间容差设置无效" % label)
            return value

        if bool(snapshot.get("depart_enabled", True)):
            depart_from, depart_to = _exact_window(
                str(snapshot.get("depart_at", "07:00")), tolerance("depart_tolerance", "出发")
            )
        else:
            depart_from, depart_to = "00:00", "23:59"
        if bool(snapshot.get("arrive_enabled", True)):
            arrive_from, arrive_to = _exact_window(
                str(snapshot.get("arrive_at", "08:00")), tolerance("arrive_tolerance", "到达")
            )
        else:
            arrive_from, arrive_to = "00:00", "23:59"
    elif time_mode == "range":
        times = {}
        for key, label in (
            ("depart_from", "出发时间下限"), ("depart_to", "出发时间上限"),
            ("arrive_from", "到达时间下限"), ("arrive_to", "到达时间上限"),
        ):
            normalized = _valid_clock(snapshot.get(key))
            if normalized is None:
                raise ValueError("%s 格式应为 HH:MM（00:00–23:59）" % label)
            times[key] = normalized
        if times["depart_from"] > times["depart_to"]:
            raise ValueError("出发时间下限晚于上限")
        if times["arrive_from"] > times["arrive_to"]:
            raise ValueError("到达时间下限晚于上限")
        depart_from, depart_to = times["depart_from"], times["depart_to"]
        arrive_from, arrive_to = times["arrive_from"], times["arrive_to"]
    else:
        raise ValueError("时间匹配方式无效")

    raw_passengers = snapshot.get("selected_passengers", [])
    passengers = tuple(dict.fromkeys(
        str(name).strip() for name in (raw_passengers if isinstance(raw_passengers, list) else [])
        if str(name).strip()
    ))
    labels = snapshot.get("passenger_ticket_labels", {})
    labels = labels if isinstance(labels, dict) else {}
    type_codes = {"成人票": "1", "学生票": "3"}
    passenger_types = []
    for name in passengers:
        label = labels.get(name)
        if label in type_codes:
            passenger_types.append((name, type_codes[label]))
    if mode in (MODE_BUY, MODE_SALE, MODE_VALIDATE) and not passengers:
        raise ValueError("抢票模式必须至少勾选一位乘车人")

    try:
        interval = float(snapshot.get("interval", "4"))
    except (TypeError, ValueError):
        raise ValueError("轮询间隔必须为数字")
    if not (3.0 <= interval <= 3600.0):
        raise ValueError("轮询间隔应在 3 到 3600 秒之间")
    try:
        presale_days = int(snapshot.get("presale_days", 15) or 15)
    except (TypeError, ValueError):
        raise ValueError("提前天数应为整数")
    target = TripTarget(
        from_station=frm, to_station=to, from_code=from_code, to_code=to_code,
        train_date=date_text, trains=trains, seats=tuple(seats),
        from_options=from_options, to_options=to_options,
        passengers=passengers,
        ticket_type=None, passenger_ticket_types=tuple(passenger_types),
        exclude_trains=exclude_trains, train_types=train_types, sort_by=sort_by,
        depart_from=depart_from, depart_to=depart_to,
        arrive_from=arrive_from, arrive_to=arrive_to,
        sale_date=str(snapshot.get("sale_date", "") or "").strip(),
        sale_time=str(snapshot.get("sale_time", "") or "").strip(),
        presale_days=presale_days,
    )
    return target, interval

LOGIN_KEEPALIVE_INTERVAL_MS = 15 * 60 * 1000
TICKET_OPTIONS = ["成人票", "学生票", "按账号原票种"]
