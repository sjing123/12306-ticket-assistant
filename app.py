# -*- coding: utf-8 -*-
"""12306 桌面端：现代化工作台、自主选票偏好、扫码登录与安全下单。"""
from __future__ import annotations

import base64
import calendar
import datetime
import json
import os
import queue
import re
import tempfile
import threading
import time
import tkinter as tk
import webbrowser
from dataclasses import replace
from tkinter import messagebox, scrolledtext, simpledialog, ttk
from urllib.parse import quote

from credentials import (
    archive_account, list_accounts, quarantine_duplicate_accounts, safe_account_name,
)
from candidate_plan_dialog import CandidatePlanDialog
from candidate_checkup import ReadonlyCheckCancelled, run_readonly_check
from domain import (
    MODE_BUY, MODE_SALE, MODE_VALIDATE, MODE_WATCH, OUTCOME_AUTH, OUTCOME_ERROR, OUTCOME_EXHAUSTED,
    OUTCOME_ORDERED, OUTCOME_STOPPED, OUTCOME_UNCERTAIN, OUTCOME_VALIDATED,
    SEAT_CHOICES, SUCCESS_STOP_ALL, SUCCESS_STOP_GROUP, SUCCESS_STOP_NONE,
    SUCCESS_STOP_POLICIES, TICKET_TYPES, TRAIN_SORT_CODES, TRAIN_SORT_LABELS,
    TRAIN_TYPE_CODES, TRAIN_TYPE_LABELS, RunnerJob, RuntimePolicy, TripTarget,
)
from engine import TaskCoordinator
from errors import AccountBindingError, AuthExpired, ConfigError
from background_tasks import (
    BackgroundTaskRegistry, HEARTBEAT_GRACE_MS, account_budget_ms, route_budget_ms,
)
from battle_report import build_battle_report, suggest_relaxations
from close_confirm import ask_close_action
from passenger_guard import find_startup_conflicts, find_conflicting_jobs
from scenario_store import (
    load_scenarios, make_scenario, save_scenarios, scenario_sale_datetime, scenario_sale_key,
)
from single_instance import SingleInstanceLock, activate_existing_window
from tray_support import SystemTray
from login_qr import (
    QrLogin, STATE_EXPIRED, STATE_OK, STATE_SCANNED, resolve_account_identity,
    save_logged_in_account, verify_cookie,
)
from logging_utils import account_prefix, configure_logging, redact_text
from notify import AsyncNotifier, send_all_sync
from notify_dialog import NotifySettingsDialog
from order_review_dialog import OrderReviewDialog
from result_card_dialog import ResultCardDialog
from query import (
    RouteTicketCollector, candidate_and_waitlist_report, discover_query_path, query,
    train_type_key,
)
from session import RailSession
from settings import parse_notify, read_notify_config, read_station_aliases_config, save_notify_config
from server_clock import (
    estimate_sale_date, format_china_time, parse_china_datetime, sale_start_datetime,
)
from state import OrderJournal
from station import code_of, load_stations
from station_rules import StationAliasRules, station_choices
from runtime_paths import app_dir, resource_dir
from ui_kit import (
    AMBER, AMBER_DARK, AMBER_SOFT, BG, BORDER, Card, DialogHeader, GREEN, GREEN_DARK,
    GREEN_SOFT, INPUT_BORDER, LogoMark, MUTED, NAVY, NavItem, PRIMARY,
    PRIMARY_DARK, PRIMARY_HOVER, PRIMARY_SOFT, RED, RED_DARK, RED_SOFT,
    ROW_BG, SIDEBAR, SIDEBAR_LINE, SIDEBAR_MUTED, ScrollFrame, SURFACE, SURFACE_ALT,
    TEXT, TEXT_SECONDARY,
)

HERE = app_dir()
RESOURCE_DIR = resource_dir()
CONFIG_FILE = os.path.join(HERE, "config.yaml")
LOG_DIR = os.path.join(HERE, "cache", "logs")
PREF_FILE = os.path.join(HERE, "cache", "ui_preferences.json")


def _read_app_version() -> str:
    try:
        with open(os.path.join(HERE, "VERSION"), "r", encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


APP_VERSION = _read_app_version()
APP_TITLE = "12306 选票助手（公开版）" + ((" v%s" % APP_VERSION) if APP_VERSION else "")

CARD = SURFACE
STATION_ALIAS_RULES = read_station_aliases_config(CONFIG_FILE)

TICKET_OPTIONS = ["成人票", "学生票", "按账号原票种"]
SORT_LABEL_TO_CODE = {label: code for code, label in TRAIN_SORT_LABELS.items()}
CLOCK_RE = re.compile(r"^\d{1,2}:\d{2}$")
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


def default_preferences() -> dict:
    return {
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
        "sale_window_seconds": 180,
        "sale_interval": 3.0,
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
    ):
        value = raw.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and minimum <= value <= maximum:
            prefs[key] = float(value)
    sale_interval = raw.get("sale_interval")
    if isinstance(sale_interval, (int, float)) and not isinstance(sale_interval, bool) and 3.0 <= sale_interval <= 30.0:
        prefs["sale_interval"] = float(sale_interval)
    account_targets = raw.get("account_targets")
    if isinstance(account_targets, dict):
        prefs["account_targets"] = {
            str(name): dict(snapshot)
            for name, snapshot in account_targets.items()
            if isinstance(name, str) and name and isinstance(snapshot, dict)
        }
    return prefs


def save_ui_preferences(data: dict, path: str = PREF_FILE) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    fd, temp_path = tempfile.mkstemp(prefix=".ui-prefs-", suffix=".tmp", dir=os.path.dirname(os.path.abspath(path)))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        os.replace(temp_path, path)
    finally:
        if os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                pass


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


def _format_wait(seconds: float) -> str:
    total = int(max(0, seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return "%d小时%02d分%02d秒" % (hours, minutes, secs)
    if minutes:
        return "%d分%02d秒" % (minutes, secs)
    return "%d秒" % secs


class TimePicker(ttk.Frame):
    """小时、分钟下拉组成的精确时间选择器，继续写入原有的 HH:MM 字符串变量。"""

    HOURS = tuple("%02d" % hour for hour in range(24))
    MINUTES = tuple("%02d" % minute for minute in range(60))

    def __init__(self, master, textvariable: tk.StringVar):
        super().__init__(master, style="Card.TFrame")
        self.var = textvariable
        self.hour_var = tk.StringVar(value="00")
        self.minute_var = tk.StringVar(value="00")
        self.hour_box = ttk.Combobox(
            self, textvariable=self.hour_var, values=self.HOURS,
            state="readonly", width=3, height=8,
        )
        self.hour_box.pack(side="left")
        ttk.Label(self, text=":", style="Card.TLabel").pack(side="left", padx=2)
        self.minute_box = ttk.Combobox(
            self, textvariable=self.minute_var, values=self.MINUTES,
            state="readonly", width=3, height=10,
        )
        self.minute_box.pack(side="left")
        self.hour_box.bind("<<ComboboxSelected>>", self._changed)
        self.minute_box.bind("<<ComboboxSelected>>", self._changed)
        self._trace_id = self.var.trace_add("write", self._sync_from_var)
        self._sync_from_var()

    def _sync_from_var(self, *_args):
        value = _valid_clock(self.var.get())
        if not value:
            return
        hour, minute = value.split(":", 1)
        if self.hour_var.get() != hour:
            self.hour_var.set(hour)
        if self.minute_var.get() != minute:
            self.minute_var.set(minute)

    def _changed(self, _event=None):
        value = "%s:%s" % (self.hour_var.get(), self.minute_var.get())
        if self.var.get() != value:
            self.var.set(value)

    def set_enabled(self, enabled: bool):
        state = "readonly" if enabled else "disabled"
        self.hour_box.configure(state=state)
        self.minute_box.configure(state=state)


class TimeRangePicker(ttk.Frame):
    """常用时段预设 + 起止时间选择器。"""

    PRESETS = (
        ("全天", "00:00", "23:59"),
        ("凌晨 00:00–06:00", "00:00", "06:00"),
        ("上午 06:00–12:00", "06:00", "12:00"),
        ("下午 12:00–18:00", "12:00", "18:00"),
        ("晚间 18:00–23:59", "18:00", "23:59"),
        ("自定义", "", ""),
    )

    def __init__(self, master, start_var: tk.StringVar, end_var: tk.StringVar):
        super().__init__(master, style="Card.TFrame")
        self.start_var = start_var
        self.end_var = end_var
        self.preset_var = tk.StringVar(value="全天")
        self._syncing = False
        self.preset_box = ttk.Combobox(
            self, textvariable=self.preset_var, state="readonly", width=19,
            values=[item[0] for item in self.PRESETS], height=7,
        )
        self.preset_box.pack(side="left")
        self.preset_box.bind("<<ComboboxSelected>>", self._on_preset)
        self.start_picker = TimePicker(self, start_var)
        self.start_picker.pack(side="left", padx=(10, 4))
        ttk.Label(self, text="至", style="Card.TLabel").pack(side="left")
        self.end_picker = TimePicker(self, end_var)
        self.end_picker.pack(side="left", padx=(4, 0))
        self._trace_start = start_var.trace_add("write", self._sync_preset)
        self._trace_end = end_var.trace_add("write", self._sync_preset)
        self._sync_preset()

    def _on_preset(self, _event=None):
        label = self.preset_var.get()
        for name, start, end in self.PRESETS:
            if name == label and start:
                self._syncing = True
                try:
                    self.start_var.set(start)
                    self.end_var.set(end)
                finally:
                    self._syncing = False
                return

    def _sync_preset(self, *_args):
        if self._syncing:
            return
        low = _valid_clock(self.start_var.get())
        high = _valid_clock(self.end_var.get())
        label = "自定义"
        for name, start, end in self.PRESETS:
            if start and low == start and high == end:
                label = name
                break
        if self.preset_var.get() != label:
            self.preset_var.set(label)


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(APP_TITLE)
        screen_w = self.winfo_screenwidth()
        screen_h = self.winfo_screenheight()
        win_w = min(1220, max(980, screen_w - 80))
        win_h = min(840, max(700, screen_h - 120))
        self.geometry(
            "%dx%d+%d+%d"
            % (win_w, win_h, max(0, (screen_w - win_w) // 2), max(0, (screen_h - win_h) // 2))
        )
        self.minsize(min(1180, win_w), min(700, win_h))
        self.configure(bg=BG)
        self.prefs = load_ui_preferences()

        self.events: "queue.Queue" = queue.Queue()
        self.account_cookies: dict[str, str] = {}
        self.account_targets: dict[str, dict] = dict(self.prefs.get("account_targets") or {})
        self.account_vars: dict[str, tk.BooleanVar] = {}
        self.account_status: dict[str, str] = {}
        self.account_contacts: dict[str, list[str]] = {}
        self.task_rows: dict[str, dict] = {}
        self.job_by_id: dict[str, RunnerJob] = {}
        self.account_btns: dict[str, ttk.Checkbutton] = {}
        self.contact_vars: dict[str, tk.BooleanVar] = {}
        self.contact_ticket_vars: dict[str, tk.StringVar] = {}
        self.train_type_vars: dict[str, tk.BooleanVar] = {}
        self._running = False
        self._run_mode: str | None = None
        self._checking_login = False
        self._previewing = False
        self._stop_requested = False
        self._close_when_done = False
        self._shutdown_done = False
        self._competition: TaskCoordinator | None = None
        self._outcomes: list = []
        self._announced_order_runs: set = set()
        self._remaining = 0
        self._qr_dialog: QrDialog | None = None
        self._account_dialog: AccountManagerDialog | None = None
        self._notify_dialog: NotifySettingsDialog | None = None
        self._order_review_dialog: OrderReviewDialog | None = None
        self._preview_dialog: PreviewDialog | None = None
        self._date_dialog: CalendarDialog | None = None

        self._log_dir = os.environ.get("TICKET12306_LOG_DIR") or LOG_DIR
        self._log = configure_logging(
            self._log_dir, gui_callback=lambda line: self.events.put(("log", line))
        )
        self.stations = load_stations()
        self.station_names = sorted({
            name for name in self.stations
            if any("\u4e00" <= ch <= "\u9fff" for ch in name)
        })
        self.journal = OrderJournal()
        self.notifier = AsyncNotifier(read_notify_config(CONFIG_FILE))

        self.accounts = list_accounts()
        self.account_cookies = dict(self.accounts)
        for name in list(self.account_targets):
            if name not in self.account_cookies:
                self.account_targets.pop(name, None)
        self.account_vars = {name: tk.BooleanVar(value=True) for name, _ in self.accounts}
        self.selected_seats = list(self.prefs["seats"])
        self.station_alias_rules = read_station_aliases_config(CONFIG_FILE)
        self.interval_var = tk.StringVar(value=str(self.prefs["interval"]))
        self.success_policy_var = tk.StringVar(
            value=SUCCESS_POLICY_LABELS.get(
                self.prefs.get("success_policy", SUCCESS_STOP_GROUP),
                SUCCESS_POLICY_LABELS[SUCCESS_STOP_GROUP],
            )
        )
        self.max_orders_var = tk.StringVar(value=str(self.prefs.get("max_orders", 0)))
        self.login_var = tk.StringVar(value="登录态：未检查")
        self.state_var = tk.StringVar(value="就绪：设置选票条件后，可先查询可选票")
        self.page_title_var = tk.StringVar(value="行程与车次")
        self.page_subtitle_var = tk.StringVar(value="")
        self.account_chip_var = tk.StringVar(value="账号未检查")
        self.dock_summary_var = tk.StringVar(value="")
        self.tip_var = tk.StringVar(value="")
        self.nav_items: dict[str, NavItem] = {}
        self._pages: dict[str, tk.Frame] = {}
        self._current_page = ""
        self._log_buffer: list[str] = []
        self._login_check_generation = 0
        self._login_check_watchdog = None
        self._candidate_checkup_generation = 0
        self._candidate_checkup_watchdog = None
        self._preview_watchdog = None
        self._preview_generation = 0
        self._preview_cancel = None
        self._task_registry = BackgroundTaskRegistry()
        self._preview_task = None
        self._preview_budget_seconds = 30.0
        self._candidate_checkup_task = None
        self._candidate_checkup_budget_seconds = 30.0
        self._login_check_budget_seconds = 30.0
        self._linked_stop_reasons: dict[str, str] = {}
        self.scenarios: dict[str, dict] = load_scenarios()
        self._scenario_dialog = None
        self._scenario_loaded_for = ""
        self._schedule_logged: set = set()
        self._schedule_tick_id = None
        self._tray = None
        self._force_exit = False
        self._tray_hint_shown = False
        self._tray_exit_requested = False

        self._configure_styles()
        self.sale_cfg = {
            "sale_date": "",
            "sale_time": self.prefs["sale_time"],
            "presale_days": int(self.prefs["presale_days"]),
            "sale_lead_seconds": float(self.prefs["sale_lead_seconds"]),
            "sale_window_seconds": float(self.prefs["sale_window_seconds"]),
            "sale_interval": float(self.prefs["sale_interval"]),
        }
        self._sale_dialog: SaleModeDialog | None = None
        self._build_ui()
        self._fit_initial_window()
        self.after(120, self._drain_events)
        self.after(400, self.check_login)
        self.after(1000, self._schedule_tick)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def _fit_initial_window(self):
        """初始窗口按内容请求尺寸自适应（不超过屏幕可用范围）；更小屏幕由 page_scroll 滚动兜底。"""
        try:
            self.update_idletasks()
            page_w = max(1, self.page_scroll.inner.winfo_reqwidth())
            page_h = max(1, self.page_scroll.inner.winfo_reqheight())
            self.page_scroll.canvas.configure(width=page_w, height=page_h)
            self.update_idletasks()
            screen_w = self.winfo_screenwidth()
            screen_h = self.winfo_screenheight()
            req_w = max(1220, self.winfo_reqwidth())
            req_h = max(840, self.winfo_reqheight())
            avail_w = max(980, screen_w - 40)
            avail_h = max(700, screen_h - 80)
            win_w = min(req_w, avail_w)
            win_h = min(req_h, avail_h)
            self.geometry(
                "%dx%d+%d+%d"
                % (
                    win_w, win_h,
                    max(0, (screen_w - win_w) // 2),
                    max(0, (screen_h - win_h) // 2),
                )
            )
            self.minsize(min(1100, win_w), min(640, win_h))
        except tk.TclError:
            pass

    # ---------------- 样式与界面 ----------------

    def _configure_styles(self):
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        base_font = ("Microsoft YaHei UI", 10)
        bold_font = ("Microsoft YaHei UI", 10, "bold")
        small_font = ("Microsoft YaHei UI", 9)
        style.configure(".", font=base_font, background=BG, foreground=TEXT)
        style.configure("TFrame", background=BG)
        style.configure("Card.TFrame", background=SURFACE)
        style.configure("TLabel", background=BG, foreground=TEXT)
        style.configure("Card.TLabel", background=SURFACE, foreground=TEXT)
        style.configure("Muted.TLabel", background=SURFACE, foreground=MUTED)
        style.configure("Status.TLabel", background=SURFACE, foreground=GREEN, font=bold_font)
        style.configure(
            "TLabelframe", background=SURFACE, bordercolor=BORDER,
            relief="solid", borderwidth=1, lightcolor=BORDER, darkcolor=BORDER,
        )
        style.configure(
            "TLabelframe.Label", background=SURFACE, foreground=TEXT, font=bold_font,
        )
        style.configure(
            "TButton", padding=(12, 8), background="#EEF2F7", foreground=TEXT_SECONDARY,
            borderwidth=0, focusthickness=0, relief="flat", font=base_font,
        )
        style.map(
            "TButton",
            background=[("active", "#E2E8F0"), ("disabled", "#F1F5F9")],
            foreground=[("disabled", "#94A3B8")],
        )
        style.configure(
            "Accent.TButton", padding=(14, 8), background=PRIMARY,
            foreground="white", borderwidth=0, focusthickness=0, font=bold_font,
        )
        style.map(
            "Accent.TButton",
            background=[("active", PRIMARY_HOVER), ("disabled", "#BFDBFE")],
            foreground=[("disabled", "#EFF6FF")],
        )
        style.configure(
            "Success.TButton", padding=(14, 8), background=GREEN,
            foreground="white", borderwidth=0, focusthickness=0, font=bold_font,
        )
        style.map(
            "Success.TButton",
            background=[("active", GREEN_DARK), ("disabled", "#A7F3D0")],
            foreground=[("disabled", "#ECFDF5")],
        )
        style.configure(
            "Sale.TButton", padding=(14, 8), background=AMBER,
            foreground="white", borderwidth=0, focusthickness=0, font=bold_font,
        )
        style.map(
            "Sale.TButton",
            background=[("active", AMBER_DARK), ("disabled", "#FDE68A")],
            foreground=[("disabled", "#FFFBEB")],
        )
        style.configure(
            "Danger.TButton", padding=(10, 8), background=RED_SOFT,
            foreground=RED_DARK, borderwidth=0, focusthickness=0, font=bold_font,
        )
        style.map(
            "Danger.TButton",
            background=[("active", "#FEE2E2"), ("disabled", "#F8FAFC")],
            foreground=[("disabled", "#94A3B8")],
        )
        style.configure(
            "Soft.TButton", padding=(10, 8), background=PRIMARY_SOFT,
            foreground=PRIMARY_DARK, borderwidth=0, focusthickness=0, font=bold_font,
        )
        style.map(
            "Soft.TButton",
            background=[("active", "#DBEAFE"), ("disabled", "#F1F5F9")],
            foreground=[("disabled", "#94A3B8")],
        )
        style.configure(
            "Ghost.TButton", padding=(10, 8), background="#F1F5F9",
            foreground=TEXT_SECONDARY, borderwidth=0, focusthickness=0, font=bold_font,
        )
        style.map(
            "Ghost.TButton",
            background=[("active", "#E2E8F0"), ("disabled", "#F8FAFC")],
            foreground=[("disabled", "#94A3B8")],
        )
        style.configure(
            "Warm.TButton", padding=(10, 8), background=AMBER_SOFT,
            foreground=AMBER_DARK, borderwidth=0, focusthickness=0, font=bold_font,
        )
        style.map(
            "Warm.TButton",
            background=[("active", "#FFEDD5"), ("disabled", "#F8FAFC")],
            foreground=[("disabled", "#94A3B8")],
        )
        for name, background, foreground, hover in (
            ("Small.TButton", "#F1F5F9", TEXT_SECONDARY, "#E2E8F0"),
            ("SmallAccent.TButton", PRIMARY_SOFT, PRIMARY_DARK, "#DBEAFE"),
            ("SmallWarm.TButton", AMBER_SOFT, AMBER_DARK, "#FFEDD5"),
            ("SmallDanger.TButton", RED_SOFT, RED_DARK, "#FEE2E2"),
        ):
            style.configure(
                name, padding=(9, 5), background=background, foreground=foreground,
                borderwidth=0, focusthickness=0, font=small_font,
            )
            style.map(
                name,
                background=[("active", hover), ("disabled", "#F8FAFC")],
                foreground=[("disabled", "#94A3B8")],
            )
        style.configure("TCheckbutton", background=SURFACE, font=base_font)
        style.map("TCheckbutton", background=[("active", SURFACE)])
        style.configure("TRadiobutton", background=SURFACE, font=base_font)
        style.map("TRadiobutton", background=[("active", SURFACE)])
        style.configure("Row.TCheckbutton", background=ROW_BG, font=base_font, foreground=TEXT)
        style.map("Row.TCheckbutton", background=[("active", ROW_BG)])
        style.configure(
            "Account.TCheckbutton", background=ROW_BG, foreground=TEXT, font=bold_font,
        )
        style.map("Account.TCheckbutton", background=[("active", ROW_BG)])
        style.configure("Row.TLabel", background=ROW_BG, foreground=TEXT, font=base_font)
        style.configure("RowMuted.TLabel", background=ROW_BG, foreground=MUTED, font=small_font)
        style.configure(
            "TEntry", fieldbackground="white", foreground=TEXT, bordercolor=INPUT_BORDER,
            lightcolor=INPUT_BORDER, darkcolor=INPUT_BORDER, padding=(8, 6),
            insertcolor=TEXT, borderwidth=1,
        )
        style.map(
            "TEntry",
            bordercolor=[("focus", PRIMARY), ("disabled", BORDER)],
            lightcolor=[("focus", PRIMARY), ("disabled", BORDER)],
            darkcolor=[("focus", PRIMARY), ("disabled", BORDER)],
            fieldbackground=[("disabled", "#F8FAFC")],
        )
        style.configure(
            "TCombobox", fieldbackground="white", background="#F1F5F9",
            foreground=TEXT, arrowcolor=TEXT_SECONDARY, bordercolor=INPUT_BORDER,
            lightcolor=INPUT_BORDER, darkcolor=INPUT_BORDER, padding=(8, 6),
            arrowsize=13, borderwidth=1,
        )
        style.map(
            "TCombobox",
            fieldbackground=[("readonly", "white"), ("disabled", "#F8FAFC")],
            foreground=[("disabled", "#94A3B8")],
            selectbackground=[("readonly", "white")],
            selectforeground=[("readonly", TEXT)],
            bordercolor=[("focus", PRIMARY), ("disabled", BORDER)],
            lightcolor=[("focus", PRIMARY), ("disabled", BORDER)],
            darkcolor=[("focus", PRIMARY), ("disabled", BORDER)],
            arrowcolor=[("disabled", "#CBD5E1")],
        )
        style.configure(
            "TSpinbox", fieldbackground="white", foreground=TEXT, background="#F1F5F9",
            arrowcolor=TEXT_SECONDARY, bordercolor=INPUT_BORDER, lightcolor=INPUT_BORDER,
            darkcolor=INPUT_BORDER, padding=(8, 6), arrowsize=12, borderwidth=1,
        )
        style.map(
            "TSpinbox",
            fieldbackground=[("disabled", "#F8FAFC")],
            bordercolor=[("focus", PRIMARY), ("disabled", BORDER)],
            lightcolor=[("focus", PRIMARY), ("disabled", BORDER)],
            darkcolor=[("focus", PRIMARY), ("disabled", BORDER)],
        )
        style.configure(
            "Vertical.TScrollbar", background="#E2E8F0", troughcolor=SURFACE_ALT,
            bordercolor=SURFACE_ALT, arrowcolor=MUTED, lightcolor="#E2E8F0",
            darkcolor="#E2E8F0", relief="flat", borderwidth=0, arrowsize=12,
        )
        style.map("Vertical.TScrollbar", background=[("active", "#CBD5E1")])
        style.configure(
            "Treeview", rowheight=34, background="white", fieldbackground="white",
            foreground=TEXT, borderwidth=0, relief="flat", font=base_font,
        )
        style.configure(
            "Treeview.Heading", background="#F8FAFC", foreground=MUTED,
            relief="flat", borderwidth=0, padding=(8, 9), font=small_font,
        )
        style.map(
            "Treeview",
            background=[("selected", "#DBEAFE")],
            foreground=[("selected", TEXT)],
        )
        style.map("Treeview.Heading", background=[("active", "#F1F5F9")])

    def _build_ui(self):
        self.sidebar = tk.Frame(self, bg=SIDEBAR, width=228)
        self.sidebar.pack(side="left", fill="y")
        self.sidebar.pack_propagate(False)
        self._build_sidebar()

        self.main = tk.Frame(self, bg=BG)
        self.main.pack(side="left", fill="both", expand=True)
        self._build_header()
        self._build_action_bar()

        # 主内容区放进可滚动容器：默认窗口自适应内容宽度；屏幕较小时显示滚动条而不裁剪页面。
        self.page_scroll = ScrollFrame(self.main, bg=BG, horizontal=True, vertical=True)
        self.page_scroll.pack(fill="both", expand=True, padx=24, pady=(10, 4))
        self.page_host = self.page_scroll.inner
        self.page_host.grid_rowconfigure(0, weight=1)
        self.page_host.grid_columnconfigure(0, weight=1)
        for key in ("trip", "people", "tasks", "log", "accounts"):
            page = tk.Frame(self.page_host, bg=BG)
            page.grid(row=0, column=0, sticky="nsew")
            self._pages[key] = page
        self.tab_trip = self._pages["trip"]
        self.tab_people = self._pages["people"]
        self.tab_tasks = self._pages["tasks"]
        self.tab_log = self._pages["log"]
        self.tab_accounts = self._pages["accounts"]
        self._built_pages: set[str] = set()
        self._ensure_page("trip")
        self._bind_dock_summary_traces()
        self._update_dock_summary()
        self._show_page("trip")

    def _ensure_page(self, key: str):
        """按需构建页面：启动时只建行程页，其余页面首次打开时再创建。"""
        pages = getattr(self, "_pages", {})
        if key not in pages or key in getattr(self, "_built_pages", set()):
            return
        self._built_pages.add(key)
        builders = {
            "trip": self._build_trip_tab,
            "people": self._build_people_tab,
            "tasks": self._build_tasks_tab,
            "log": self._build_log_tab,
            "accounts": self._build_accounts_tab,
        }
        builder = builders.get(key)
        if builder is None:
            return
        builder()
        if key == "people":
            self._render_seat_list()
            self._render_contacts(getattr(self, "_pending_contact_names", None))
        elif key == "accounts":
            self._render_accounts()
        elif key == "tasks":
            self._refresh_task_summary(final=False)
        elif key == "log":
            self._flush_log_buffer()

    def _build_sidebar(self):
        brand = tk.Frame(self.sidebar, bg=SIDEBAR)
        brand.pack(fill="x", padx=16, pady=(20, 18))
        LogoMark(brand).pack(side="left")
        brand_text = tk.Frame(brand, bg=SIDEBAR)
        brand_text.pack(side="left", padx=(10, 0))
        tk.Label(
            brand_text, text="12306 选票助手", bg=SIDEBAR, fg="white",
            font=("Microsoft YaHei UI", 13, "bold"),
        ).pack(anchor="w")
        tk.Label(
            brand_text, text="余票监控 · 优选车次", bg=SIDEBAR, fg=SIDEBAR_MUTED,
            font=("Microsoft YaHei UI", 8),
        ).pack(anchor="w", pady=(3, 0))

        tk.Label(
            self.sidebar, text="购票准备", bg=SIDEBAR, fg="#7E9BBD",
            font=("Microsoft YaHei UI", 8, "bold"),
        ).pack(anchor="w", padx=22, pady=(4, 6))
        for key, badge, title in (
            ("trip", "01", "行程与车次"),
            ("people", "02", "席别与乘车人"),
            ("tasks", "03", "任务进度"),
            ("log", "04", "运行日志"),
        ):
            item = NavItem(
                self.sidebar, badge, title,
                command=lambda page_key=key: self._show_page(page_key),
            )
            item.pack(fill="x", padx=8, pady=2)
            self.nav_items[key] = item

        tk.Frame(self.sidebar, bg=SIDEBAR_LINE, height=1).pack(
            fill="x", padx=18, pady=(14, 12),
        )
        tk.Label(
            self.sidebar, text="账号与偏好", bg=SIDEBAR, fg="#7E9BBD",
            font=("Microsoft YaHei UI", 8, "bold"),
        ).pack(anchor="w", padx=22, pady=(0, 6))
        account_item = NavItem(
            self.sidebar, "05", "账号与登录",
            command=lambda: self._show_page("accounts"),
        )
        account_item.pack(fill="x", padx=8, pady=2)
        self.nav_items["accounts"] = account_item

        bottom = tk.Frame(self.sidebar, bg=SIDEBAR)
        bottom.pack(side="bottom", fill="x", padx=16, pady=(8, 14))
        tip = tk.Frame(
            bottom, bg="#153556", highlightbackground=SIDEBAR_LINE, highlightthickness=1,
        )
        tip.pack(fill="x", pady=(0, 10))
        tk.Label(
            tip, text="小提示", bg="#153556", fg="#93C5FD",
            font=("Microsoft YaHei UI", 8, "bold"),
        ).pack(anchor="w", padx=12, pady=(10, 4))
        tk.Label(
            tip, textvariable=self.tip_var, bg="#153556", fg="#D6E4F7",
            font=("Microsoft YaHei UI", 8), wraplength=168, justify="left",
        ).pack(anchor="w", padx=12, pady=(0, 10))
        tk.Label(
            bottom, text="本地运行 · 登录信息仅保存在本机", bg=SIDEBAR, fg=SIDEBAR_MUTED,
            font=("Microsoft YaHei UI", 8),
        ).pack(anchor="w")

    def _build_header(self):
        header = tk.Frame(self.main, bg=SURFACE, height=68)
        header.pack(fill="x")
        header.pack_propagate(False)
        left = tk.Frame(header, bg=SURFACE)
        left.pack(side="left", padx=(24, 0), pady=8)
        tk.Label(
            left, textvariable=self.page_title_var, bg=SURFACE, fg=TEXT,
            font=("Microsoft YaHei UI", 16, "bold"),
        ).pack(anchor="w")
        tk.Label(
            left, textvariable=self.page_subtitle_var, bg=SURFACE, fg=MUTED,
            font=("Microsoft YaHei UI", 9),
        ).pack(anchor="w", pady=(2, 0))

        right = tk.Frame(header, bg=SURFACE)
        right.pack(side="right", padx=(0, 22))
        self.qr_btn = ttk.Button(
            right, text="扫码登录", command=self.open_qr_dialog, style="Accent.TButton",
        )
        self.qr_btn.pack(side="right", padx=(8, 0))
        self.login_btn = ttk.Button(
            right, text="检查登录", command=self.check_login, style="Soft.TButton",
        )
        self.login_btn.pack(side="right", padx=(8, 0))
        self.more_btn = ttk.Menubutton(right, text="更多 ▾", style="Soft.TButton")
        self.more_menu = tk.Menu(self.more_btn, tearoff=0)
        self.more_menu.add_command(label="通知设置", command=self.open_notify_settings)
        self.more_menu.add_command(label="候补查询页", command=self.open_official_waitlist)
        self.more_menu.add_command(label="待核对订单", command=self.open_order_review)
        self.more_btn.configure(menu=self.more_menu)
        self.more_btn.pack(side="right", padx=(8, 0))
        self.account_chip = tk.Label(
            right, textvariable=self.account_chip_var, bg="#F1F5F9", fg=TEXT_SECONDARY,
            padx=12, pady=6, font=("Microsoft YaHei UI", 9, "bold"),
        )
        self.account_chip.pack(side="right")
        tk.Frame(self.main, bg=BORDER, height=1).pack(fill="x")
        self.login_var.trace_add("write", self._sync_login_chip)
        self._sync_login_chip()

    def _build_action_bar(self):
        self.dock_wrap = tk.Frame(self.main, bg=BG)
        self.dock_wrap.pack(side="bottom", fill="x", padx=24, pady=(4, 10))
        card = Card(self.dock_wrap, padding=(18, 10))
        card.pack(fill="x")

        actions = tk.Frame(card.body, bg=SURFACE)
        actions.pack(side="right", padx=(12, 0))
        self.preview_btn = ttk.Button(
            actions, text="查询可选票", command=self.preview_tickets, style="Soft.TButton",
        )
        self.preview_btn.pack(side="left", padx=(0, 5))
        self.watch_btn = ttk.Button(
            actions, text="开始监控", command=lambda: self.start(MODE_WATCH),
            style="Ghost.TButton",
        )
        self.watch_btn.pack(side="left", padx=(0, 5))
        self.buy_btn = ttk.Button(
            actions, text="开始抢票", command=lambda: self.start(MODE_BUY),
            style="Success.TButton",
        )
        self.buy_btn.pack(side="left", padx=(0, 5))
        self.sale_btn = ttk.Button(
            actions, text="开售抢票", command=self.open_sale_mode, style="Warm.TButton",
        )
        self.sale_btn.pack(side="left", padx=(0, 5))
        self.stop_btn = ttk.Button(
            actions, text="停止", command=self.stop, style="Danger.TButton", state="disabled",
        )
        self.stop_btn.pack(side="left")

        left = tk.Frame(card.body, bg=SURFACE)
        left.pack(side="left", fill="both", expand=True)
        self.state_chip = tk.Frame(left, bg=PRIMARY_SOFT)
        self.state_chip.pack(anchor="w")
        self.state_dot = tk.Label(
            self.state_chip, text="●", bg=PRIMARY_SOFT, fg=PRIMARY,
            font=("Microsoft YaHei UI", 7),
        )
        self.state_dot.pack(side="left", padx=(10, 4), pady=7)
        self.state_label = tk.Label(
            self.state_chip, textvariable=self.state_var, bg=PRIMARY_SOFT,
            fg=PRIMARY_DARK, font=("Microsoft YaHei UI", 10, "bold"),
            anchor="w", justify="left", wraplength=390,
        )
        self.state_label.pack(side="left", padx=(0, 10), pady=5)
        tk.Label(
            left, textvariable=self.dock_summary_var, bg=SURFACE, fg=MUTED,
            font=("Microsoft YaHei UI", 9), anchor="w", justify="left", wraplength=430,
            height=2,
        ).pack(anchor="w", pady=(5, 0))
        self.state_var.trace_add("write", self._sync_state_pill)
        self._sync_state_pill()

    def _sync_login_chip(self, *_args):
        if not hasattr(self, "account_chip"):
            return
        text = self.login_var.get()
        if "无账号" in text or "未添加" in text:
            label, background, foreground = "未登录 · 先扫码", AMBER_SOFT, AMBER_DARK
        elif "个账号有效" in text:
            match = re.search(r"(\d+)\s*/\s*(\d+)", text)
            if match:
                valid, total = int(match.group(1)), int(match.group(2))
                if valid > 0:
                    label = "已登录 %d/%d" % (valid, total)
                    background, foreground = GREEN_SOFT, GREEN_DARK
                else:
                    label, background, foreground = "登录已失效", RED_SOFT, RED_DARK
            else:
                label, background, foreground = text.replace("登录态：", ""), "#F1F5F9", TEXT_SECONDARY
        elif "未检查" in text:
            label, background, foreground = "账号未检查", "#F1F5F9", TEXT_SECONDARY
        else:
            label = text.replace("登录态：", "")
            background, foreground = PRIMARY_SOFT, PRIMARY_DARK
        self.account_chip_var.set(label)
        self.account_chip.configure(bg=background, fg=foreground)

    def _sync_state_pill(self, *_args):
        if not hasattr(self, "state_label"):
            return
        text = self.state_var.get()
        if any(word in text for word in (
            "失败", "异常", "错误", "失效", "需调整", "需要调整", "未通过",
        )):
            background, foreground, dot = RED_SOFT, RED_DARK, RED
        elif any(word in text for word in ("已锁定", "已下单", "成功", "通过")):
            background, foreground, dot = GREEN_SOFT, GREEN_DARK, GREEN
        elif any(word in text for word in ("已停止", "待核对", "达到上限", "已结束", "暂无", "待完善")):
            background, foreground, dot = AMBER_SOFT, AMBER_DARK, AMBER
        elif any(word in text for word in (
            "运行中", "正在", "查询", "监控", "命中", "准备", "确认", "排队",
            "冲刺", "待命", "检查", "开始",
        )):
            background, foreground, dot = PRIMARY_SOFT, PRIMARY_DARK, PRIMARY
        else:
            background, foreground, dot = "#F1F5F9", TEXT_SECONDARY, MUTED
        self.state_chip.configure(bg=background)
        self.state_dot.configure(bg=background, fg=dot)
        self.state_label.configure(bg=background, fg=foreground)

    def _bind_dock_summary_traces(self):
        for variable in (
            self.from_var, self.to_var, self.date_var, self.trains_var,
            self.exclude_var, self.interval_var,
        ):
            variable.trace_add("write", self._update_dock_summary)

    def _update_dock_summary(self, *_args):
        try:
            origin = self.from_var.get().strip() or "出发站"
            destination = self.to_var.get().strip() or "到达站"
            raw_date = self.date_var.get().strip()
            try:
                chosen = datetime.datetime.strptime(raw_date, "%Y-%m-%d").date()
                date_text = chosen.strftime("%m-%d") + " 周" + "一二三四五六日"[chosen.weekday()]
            except ValueError:
                date_text = raw_date or "未选日期"
            if self.selected_seats:
                if len(self.selected_seats) == 1:
                    seat_text = self.selected_seats[0] + "优先"
                else:
                    seat_text = " > ".join(self.selected_seats[:2])
                    if len(self.selected_seats) > 2:
                        seat_text += "…"
            else:
                seat_text = "未选席别"
            codes = []
            for code in _split_train_codes(self.trains_var.get()):
                if code not in codes:
                    codes.append(code)
            if codes:
                train_text = "、".join(codes[:2]) + ("…" if len(codes) > 2 else "") + "优先"
            else:
                train_text = "自动选车"
            interval = self.interval_var.get().strip() or "4"
            self.dock_summary_var.set(
                "%s → %s · %s\n%s · %s · 每%s秒"
                % (origin, destination, date_text, seat_text, train_text, interval)
            )
        except (tk.TclError, AttributeError):
            pass

    def _update_station_rule_hint(self, *_args):
        """在行程卡片明确显示当前生效的站点白名单，隐藏未列出的近似站名。"""
        if not hasattr(self, "station_rule_hint_label"):
            return
        try:
            origin = self.from_var.get().strip()
            destination = self.to_var.get().strip()
            rules = getattr(self, "station_alias_rules", STATION_ALIAS_RULES)
            from_alts = rules.aliases_for("departure", origin) if origin else ()
            to_alts = rules.aliases_for("arrival", destination) if destination else ()
            if not from_alts and not to_alts:
                self.station_rule_hint_var.set("")
                self.station_rule_hint_label.pack_forget()
                return
            if from_alts:
                from_text = "出发站允许 %s（原站优先）" % "、".join((origin,) + tuple(from_alts))
            else:
                from_text = "出发站严格限定 %s" % (origin or "填写值")
            if to_alts:
                to_text = "到达站允许 %s（原站优先）" % "、".join((destination,) + tuple(to_alts))
            else:
                to_text = "到达站严格限定 %s" % (destination or "填写值")
            self.station_rule_hint_var.set(
                "站点白名单：%s；%s。未列出的近似站名不会匹配。" % (from_text, to_text)
            )
            if not self.station_rule_hint_label.winfo_manager():
                self.station_rule_hint_label.pack(
                    fill="x", pady=(0, 10), before=self.trip_lower,
                )
        except (tk.TclError, AttributeError):
            pass

    def _swap_stations(self):
        origin = self.from_var.get().strip()
        destination = self.to_var.get().strip()
        self.from_var.set(destination)
        self.to_var.set(origin)
        if not self._is_busy():
            self.state_var.set("已交换出发站与到达站，请确认行程")

    def _show_page(self, key: str):
        page = self._pages.get(key)
        if page is None:
            return
        self._ensure_page(key)
        page_meta = {
            "trip": (
                "行程与车次",
                "先确定日期和路线；车次条件拿不准时可以留空，让系统按规则自动挑选。",
                "优先车次和排除车次都可以留空。\n留空后，系统会按「排序方式」自动选车。",
            ),
            "people": (
                "席别与乘车人",
                "席别从上到下依次优先；勾选本次出行人，并可为每人分别选择票种。",
                "席别越靠前越优先。\n例如二等座排在一等座前，系统会先找二等座。",
            ),
            "tasks": (
                "任务进度",
                "开始任务后会自动切到这里：每个账号当前在做什么、结果如何，一眼看清。",
                "运行策略就在这一页。\n轮询间隔、成功后是否停止、订单上限都在这里。",
            ),
            "log": (
                "运行日志",
                "这里保留详细过程，便于排查问题；日常只需要看「任务进度」即可。",
                "日志脱敏后保存在本机。\n日常只看「任务进度」即可。",
            ),
            "accounts": (
                "账号与登录",
                "扫码登录后勾选要使用的账号；一个账号失效只跳过它自己，不影响其他有效账号。",
                "一个 12306 账号只绑定一个本地账号。\n换人时，请新建一个本地账号名。",
            ),
        }
        title, subtitle, tip = page_meta[key]
        self._current_page = key
        self.page_title_var.set(title)
        self.page_subtitle_var.set(subtitle)
        self.tip_var.set(tip)
        for nav_key, item in self.nav_items.items():
            item.set_active(nav_key == key)
        page.tkraise()

    @staticmethod
    def _toggle_chip(master, text, variable, command=None):
        return tk.Checkbutton(
            master, text=text, variable=variable, command=command, onvalue=True,
            offvalue=False, indicatoron=False, bg="#F1F5F9", fg=TEXT_SECONDARY,
            activebackground="#E2E8F0", activeforeground=TEXT, selectcolor=PRIMARY_SOFT,
            font=("Microsoft YaHei UI", 9, "bold"), relief="flat", bd=0,
            highlightthickness=0, padx=11, pady=5, cursor="hand2",
        )

    def _build_trip_tab(self):
        trip_card = Card(self.tab_trip, padding=(20, 12))
        trip_card.pack(fill="x", pady=(0, 10))
        trip_body = trip_card.body
        trip_head = tk.Frame(trip_body, bg=SURFACE)
        trip_head.pack(fill="x", pady=(0, 8))
        tk.Label(
            trip_head, text="行程信息", bg=SURFACE, fg=TEXT,
            font=("Microsoft YaHei UI", 11, "bold"),
        ).pack(side="left")
        tk.Label(
            trip_head, text="先确定路线和日期；中间按钮可以快速交换出发站与到达站。",
            bg=SURFACE, fg=MUTED, font=("Microsoft YaHei UI", 9),
        ).pack(side="left", padx=(10, 0), pady=(2, 0))
        ttk.Button(
            trip_head, text="候选组合 / 条件体检", command=self.open_candidate_plan,
            style="Soft.TButton",
        ).pack(side="right")
        ttk.Button(
            trip_head, text="方案库", command=self.open_scenario_library,
            style="Soft.TButton",
        ).pack(side="right", padx=(0, 6))

        fields = tk.Frame(trip_body, bg=SURFACE)
        fields.pack(fill="x")
        for column in (0, 2, 4):
            fields.grid_columnconfigure(column, weight=1, uniform="trip_field")

        def field_label(parent, text):
            return tk.Label(
                parent, text=text, bg=SURFACE, fg=TEXT_SECONDARY,
                font=("Microsoft YaHei UI", 9, "bold"), anchor="w",
            )

        origin_field = tk.Frame(fields, bg=SURFACE)
        origin_field.grid(row=0, column=0, sticky="ew")
        field_label(origin_field, "出发站").pack(anchor="w")
        self.from_var = tk.StringVar(value=self.prefs["from_station"])
        ttk.Combobox(
            origin_field, textvariable=self.from_var, values=self.station_names, width=14,
        ).pack(fill="x", pady=(5, 0))

        ttk.Button(
            fields, text="交换", width=4, command=self._swap_stations, style="Small.TButton",
        ).grid(row=0, column=1, padx=9, pady=(23, 0), sticky="w")

        destination_field = tk.Frame(fields, bg=SURFACE)
        destination_field.grid(row=0, column=2, sticky="ew")
        field_label(destination_field, "到达站").pack(anchor="w")
        self.to_var = tk.StringVar(value=self.prefs["to_station"])
        ttk.Combobox(
            destination_field, textvariable=self.to_var, values=self.station_names, width=14,
        ).pack(fill="x", pady=(5, 0))

        date_field = tk.Frame(fields, bg=SURFACE)
        date_field.grid(row=0, column=4, sticky="ew", padx=(20, 0))
        field_label(date_field, "乘车日期").pack(anchor="w")
        dates = [
            (datetime.date.today() + datetime.timedelta(days=i)).strftime("%Y-%m-%d")
            for i in range(1, 31)
        ]
        self.date_var = tk.StringVar(value=self.prefs["train_date"])
        date_holder = tk.Frame(date_field, bg=SURFACE)
        date_holder.pack(fill="x", pady=(5, 0))
        ttk.Combobox(
            date_holder, textvariable=self.date_var, values=dates, width=12,
        ).pack(side="left", fill="x", expand=True)
        ttk.Button(
            date_holder, text="选择日期", command=self.open_date_picker, style="SmallAccent.TButton",
        ).pack(side="left", padx=(6, 0))

        self.station_rule_hint_var = tk.StringVar(value="")
        self.station_rule_hint_label = tk.Label(
            self.tab_trip, textvariable=self.station_rule_hint_var, bg=PRIMARY_SOFT,
            fg=TEXT_SECONDARY, font=("Microsoft YaHei UI", 9), anchor="w",
            justify="left", padx=11, pady=6, wraplength=860,
        )
        lower = tk.Frame(self.tab_trip, bg=BG)
        lower.pack(fill="both", expand=True)
        self.trip_lower = lower
        lower.grid_columnconfigure(0, weight=1, uniform="trip_lower")
        lower.grid_columnconfigure(1, weight=1, uniform="trip_lower")
        lower.grid_rowconfigure(0, weight=1)

        # 左卡：车次范围与排序
        train_card = Card(lower, padding=(20, 12))
        train_card.grid(row=0, column=0, sticky="nsew", padx=(0, 6))
        train_body = train_card.body
        train_head = tk.Frame(train_body, bg=SURFACE)
        train_head.pack(fill="x", pady=(0, 8))
        tk.Label(
            train_head, text="车次范围", bg=SURFACE, fg=TEXT,
            font=("Microsoft YaHei UI", 11, "bold"),
        ).pack(side="left")
        tk.Label(
            train_head, text="优先和排除都可留空，不确定也没关系。",
            bg=SURFACE, fg=MUTED, font=("Microsoft YaHei UI", 9),
        ).pack(side="left", padx=(10, 0), pady=(2, 0))

        field_label(train_body, "优先车次").pack(anchor="w")
        self.trains_var = tk.StringVar(value=self.prefs["trains"])
        ttk.Entry(train_body, textvariable=self.trains_var).pack(fill="x", pady=(4, 0))
        tk.Label(
            train_body, text="按填写顺序优先；多个车次用逗号或空格分隔。",
            bg=SURFACE, fg=MUTED, font=("Microsoft YaHei UI", 8),
        ).pack(anchor="w", pady=(2, 6))

        field_label(train_body, "排除车次").pack(anchor="w")
        self.exclude_var = tk.StringVar(value=self.prefs["exclude_trains"])
        ttk.Entry(train_body, textvariable=self.exclude_var).pack(fill="x", pady=(4, 0))
        tk.Label(
            train_body, text="这些车次不买；排除条件优先于优先车次。",
            bg=SURFACE, fg=MUTED, font=("Microsoft YaHei UI", 8),
        ).pack(anchor="w", pady=(2, 6))

        type_head = tk.Frame(train_body, bg=SURFACE)
        type_head.pack(fill="x", pady=(2, 4))
        field_label(type_head, "可选车次类型（T/Z/K 属普速/其他）").pack(side="left")
        ttk.Button(
            type_head, text="全选", style="SmallAccent.TButton",
            command=self._select_all_train_types,
        ).pack(side="right")
        type_row = tk.Frame(train_body, bg=SURFACE)
        type_row.pack(fill="x")
        for code in TRAIN_TYPE_CODES:
            var = tk.BooleanVar(value=(code in self.prefs["train_types"]))
            self.train_type_vars[code] = var
            self._toggle_chip(type_row, TRAIN_TYPE_LABELS[code], var).pack(
                side="left", padx=(0, 6),
            )

        sort_row = tk.Frame(train_body, bg=SURFACE)
        sort_row.pack(fill="x", pady=(8, 0))
        field_label(sort_row, "没填优先车次时，按什么排序").pack(side="left")
        self.sort_var = tk.StringVar(value=TRAIN_SORT_LABELS[self.prefs["sort_by"]])
        ttk.Combobox(
            sort_row, textvariable=self.sort_var, state="readonly",
            values=[TRAIN_SORT_LABELS[code] for code in TRAIN_SORT_CODES], width=18,
        ).pack(side="right")

        # 右卡：时间偏好
        time_card = Card(lower, padding=(20, 12))
        time_card.grid(row=0, column=1, sticky="nsew", padx=(6, 0))
        right = time_card.body
        time_head = tk.Frame(right, bg=SURFACE)
        time_head.pack(fill="x", pady=(0, 8))
        tk.Label(
            time_head, text="时间偏好", bg=SURFACE, fg=TEXT,
            font=("Microsoft YaHei UI", 11, "bold"),
        ).pack(side="left")
        tk.Label(
            time_head, text="按时段找票请点「时间段范围」；「具体时刻」是目标±容差。",
            bg=SURFACE, fg=MUTED, font=("Microsoft YaHei UI", 9),
        ).pack(side="left", padx=(10, 0), pady=(2, 0))

        self.time_mode_var = tk.StringVar(value=self.prefs["time_mode"])
        mode_row = tk.Frame(right, bg=SURFACE)
        mode_row.pack(fill="x", pady=(0, 6))
        for label, value in (("具体时刻（目标±容差）", "exact"), ("时间段范围（起止时刻）", "range")):
            tk.Radiobutton(
                mode_row, text=label, value=value, variable=self.time_mode_var,
                command=self._on_time_mode_change, indicatoron=False,
                bg="#F1F5F9", fg=TEXT_SECONDARY, activebackground="#E2E8F0",
                activeforeground=TEXT, selectcolor=PRIMARY_SOFT,
                font=("Microsoft YaHei UI", 9, "bold"), relief="flat", bd=0,
                highlightthickness=0, padx=12, pady=5, cursor="hand2",
            ).pack(side="left", padx=(0, 6))

        self.depart_from_var = tk.StringVar(value=self.prefs["depart_from"])
        self.depart_to_var = tk.StringVar(value=self.prefs["depart_to"])
        self.arrive_from_var = tk.StringVar(value=self.prefs["arrive_from"])
        self.arrive_to_var = tk.StringVar(value=self.prefs["arrive_to"])
        self.time_panel = tk.Frame(right, bg=SURFACE)
        self.time_panel.pack(fill="x")
        self.time_panel.grid_columnconfigure(0, weight=1)

        # 主模式：直接填目标出发/到达时刻，再按容差换算成匹配区间。
        self.exact_frame = tk.Frame(self.time_panel, bg=SURFACE)
        self.exact_frame.grid(row=0, column=0, sticky="ew")
        self.depart_enabled_var = tk.BooleanVar(value=bool(self.prefs["depart_enabled"]))
        self._toggle_chip(
            self.exact_frame, "限定出发", self.depart_enabled_var, self._sync_exact_controls,
        ).grid(row=0, column=0, sticky="w", pady=4)
        self.depart_at_var = tk.StringVar(value=self.prefs["depart_at"])
        self.depart_at_picker = TimePicker(self.exact_frame, self.depart_at_var)
        self.depart_at_picker.grid(row=0, column=1, sticky="w", padx=(8, 8), pady=4)
        ttk.Label(self.exact_frame, text="容差", style="Card.TLabel").grid(
            row=0, column=2, sticky="w", pady=4
        )
        self.depart_tolerance_var = tk.StringVar(
            value=TOLERANCE_LABELS[self.prefs["depart_tolerance"]]
        )
        self.depart_tol_box = ttk.Combobox(
            self.exact_frame, textvariable=self.depart_tolerance_var,
            values=[label for label, _ in TOLERANCE_OPTIONS], state="readonly", width=15,
        )
        self.depart_tol_box.grid(row=0, column=3, sticky="w", padx=(4, 0), pady=4)

        self.arrive_enabled_var = tk.BooleanVar(value=bool(self.prefs["arrive_enabled"]))
        self._toggle_chip(
            self.exact_frame, "限定到达", self.arrive_enabled_var, self._sync_exact_controls,
        ).grid(row=1, column=0, sticky="w", pady=4)
        self.arrive_at_var = tk.StringVar(value=self.prefs["arrive_at"])
        self.arrive_at_picker = TimePicker(self.exact_frame, self.arrive_at_var)
        self.arrive_at_picker.grid(row=1, column=1, sticky="w", padx=(8, 8), pady=4)
        ttk.Label(self.exact_frame, text="容差", style="Card.TLabel").grid(
            row=1, column=2, sticky="w", pady=4
        )
        self.arrive_tolerance_var = tk.StringVar(
            value=TOLERANCE_LABELS[self.prefs["arrive_tolerance"]]
        )
        self.arrive_tol_box = ttk.Combobox(
            self.exact_frame, textvariable=self.arrive_tolerance_var,
            values=[label for label, _ in TOLERANCE_OPTIONS], state="readonly", width=15,
        )
        self.arrive_tol_box.grid(row=1, column=3, sticky="w", padx=(4, 0), pady=4)

        # 可选模式：原有时间段范围选择，保留给需要宽窗口的用户。
        self.range_frame = tk.Frame(self.time_panel, bg=SURFACE)
        self.range_frame.grid(row=0, column=0, sticky="ew")
        ttk.Label(self.range_frame, text="出发", style="Card.TLabel").grid(
            row=0, column=0, sticky="w", pady=4
        )
        self.depart_range = TimeRangePicker(
            self.range_frame, self.depart_from_var, self.depart_to_var
        )
        self.depart_range.grid(row=0, column=1, sticky="w", padx=(8, 0), pady=4)
        ttk.Label(self.range_frame, text="到达", style="Card.TLabel").grid(
            row=1, column=0, sticky="w", pady=4
        )
        self.arrive_range = TimeRangePicker(
            self.range_frame, self.arrive_from_var, self.arrive_to_var
        )
        self.arrive_range.grid(row=1, column=1, sticky="w", padx=(8, 0), pady=4)

        self.time_hint_var = tk.StringVar(value="")
        self.time_hint_label = tk.Label(
            right, textvariable=self.time_hint_var, bg=PRIMARY_SOFT, fg=TEXT_SECONDARY,
            font=("Microsoft YaHei UI", 9), wraplength=400, justify="left",
            anchor="w", padx=12, pady=9,
        )
        self.time_hint_label.pack(fill="x", pady=(8, 0))
        tk.Label(
            right,
            text="小贴士：取消勾选任一「限定」就会放宽对应条件；切换「时间段范围」可按整段时段筛选。",
            bg=SURFACE, fg=MUTED, font=("Microsoft YaHei UI", 9), wraplength=400,
            justify="left", anchor="w",
        ).pack(fill="x", pady=(6, 0))

        for variable in (
            self.time_mode_var, self.depart_enabled_var, self.arrive_enabled_var,
            self.depart_at_var, self.arrive_at_var,
            self.depart_tolerance_var, self.arrive_tolerance_var,
            self.depart_from_var, self.depart_to_var,
            self.arrive_from_var, self.arrive_to_var,
        ):
            variable.trace_add("write", self._on_time_preference_changed)
        self._on_time_mode_change()
        for variable in (
            self.depart_from_var, self.depart_to_var,
            self.arrive_from_var, self.arrive_to_var,
        ):
            variable.trace_add("write", self._update_dock_summary)
        for variable in (self.from_var, self.to_var):
            variable.trace_add("write", self._update_station_rule_hint)
        self._update_station_rule_hint()

    def _tolerance_minutes(self, variable: tk.StringVar) -> int:
        label = variable.get()
        for text, minutes in TOLERANCE_OPTIONS:
            if text == label:
                return minutes
        return 15

    def _on_time_mode_change(self):
        if self.time_mode_var.get() == "range":
            self.range_frame.tkraise()
        else:
            self.exact_frame.tkraise()
            self._sync_exact_controls()
        self._update_time_hint()

    def _sync_exact_controls(self):
        depart_on = bool(self.depart_enabled_var.get())
        arrive_on = bool(self.arrive_enabled_var.get())
        self.depart_at_picker.set_enabled(depart_on)
        self.arrive_at_picker.set_enabled(arrive_on)
        self.depart_tol_box.configure(state="readonly" if depart_on else "disabled")
        self.arrive_tol_box.configure(state="readonly" if arrive_on else "disabled")
        self._update_time_hint()

    def _on_time_preference_changed(self, *_args):
        self._update_time_hint()

    def _update_time_hint(self):
        if not hasattr(self, "time_hint_var"):
            return
        if self.time_mode_var.get() == "range":
            text = (
                "时间段匹配：出发 %s–%s；到达 %s–%s（均含边界）。"
                % (
                    self.depart_from_var.get(), self.depart_to_var.get(),
                    self.arrive_from_var.get(), self.arrive_to_var.get(),
                )
            )
            self.time_hint_var.set(text)
            return

        parts = []
        active = False
        for label, enabled_var, target_var, tolerance_var in (
            ("出发", self.depart_enabled_var, self.depart_at_var, self.depart_tolerance_var),
            ("到达", self.arrive_enabled_var, self.arrive_at_var, self.arrive_tolerance_var),
        ):
            if not enabled_var.get():
                parts.append("%s不限" % label)
                continue
            active = True
            tolerance = self._tolerance_minutes(tolerance_var)
            try:
                low, high = _exact_window(target_var.get(), tolerance)
            except ValueError:
                parts.append("%s时刻待完善" % label)
                continue
            if tolerance == 0:
                parts.append("%s目标 %s（精确到分钟）" % (label, target_var.get()))
            else:
                parts.append(
                    "%s目标 %s ±%d 分钟（实际匹配 %s–%s）"
                    % (label, target_var.get(), tolerance, low, high)
                )
        if not active:
            suffix = "。当前未限定时刻；如需按目标时刻筛选，请勾选「限定出发 / 到达」。"
        else:
            suffix = "。这是目标时刻±容差，不是出发起止时段；只有同时匹配出发与到达的车次才会进入候选。"
        self.time_hint_var.set("具体时刻匹配：" + "；".join(parts) + suffix)

    def _select_all_train_types(self):
        for variable in self.train_type_vars.values():
            variable.set(True)
        if not self._is_busy():
            self.state_var.set("已勾选全部车次类型（含 T/Z/K 等普速/其他列车）")

    def _build_people_tab(self):
        self.tab_people.grid_rowconfigure(0, weight=1)
        self.tab_people.grid_columnconfigure(1, weight=1)
        left_card = Card(self.tab_people, padding=(18, 16))
        left_card.grid(row=0, column=0, sticky="nsew", padx=(0, 6))
        left = left_card.body
        tk.Label(
            left, text="席别优先级", bg=SURFACE, fg=TEXT,
            font=("Microsoft YaHei UI", 11, "bold"),
        ).pack(anchor="w")
        tk.Label(
            left, text="从上到下依次优先；排在最上面的席别会先被匹配。",
            bg=SURFACE, fg=MUTED, font=("Microsoft YaHei UI", 9),
            wraplength=280, justify="left",
        ).pack(anchor="w", pady=(2, 10))
        self.seat_listbox = tk.Listbox(
            left, height=8, width=24, exportselection=False, activestyle="none",
            font=("Microsoft YaHei UI", 11), selectbackground="#DBEAFE",
            selectforeground=TEXT, relief="flat", highlightthickness=1,
            highlightbackground=BORDER, highlightcolor=PRIMARY, bd=0,
            bg=ROW_BG, fg=TEXT,
        )
        self.seat_listbox.pack(fill="both", expand=True, pady=(0, 10))
        add_row = tk.Frame(left, bg=SURFACE)
        add_row.pack(fill="x", pady=(0, 8))
        self.add_seat_var = tk.StringVar(value="")
        self.add_seat_box = ttk.Combobox(
            add_row, textvariable=self.add_seat_var, values=SEAT_CHOICES,
            state="readonly", width=13,
        )
        self.add_seat_box.pack(side="left", fill="x", expand=True)
        ttk.Button(
            add_row, text="添加席别", command=self._add_seat, style="SmallAccent.TButton",
        ).pack(side="left", padx=(6, 0))
        button_row = tk.Frame(left, bg=SURFACE)
        button_row.pack(fill="x")
        ttk.Button(
            button_row, text="上移", command=lambda: self._move_seat(-1), style="Small.TButton",
        ).pack(side="left", padx=(0, 6))
        ttk.Button(
            button_row, text="下移", command=lambda: self._move_seat(1), style="Small.TButton",
        ).pack(side="left", padx=(0, 6))
        ttk.Button(
            button_row, text="移除", command=self._remove_seat, style="SmallDanger.TButton",
        ).pack(side="left")
        tk.Label(
            left, bg=PRIMARY_SOFT, fg=TEXT_SECONDARY, font=("Microsoft YaHei UI", 9),
            wraplength=280, justify="left", anchor="w", padx=11, pady=9,
            text="例：把「二等座」放在「一等座」前，系统会先找二等座。也可以在「查询可选票」里直接点选。",
        ).pack(fill="x", pady=(10, 0))

        right_card = Card(self.tab_people, padding=(18, 16))
        right_card.grid(row=0, column=1, sticky="nsew", padx=(6, 0))
        right = right_card.body
        tk.Label(
            right, text="乘车人与票种", bg=SURFACE, fg=TEXT,
            font=("Microsoft YaHei UI", 11, "bold"),
        ).pack(anchor="w")
        tk.Label(
            right, text="勾选本次出行人；每位乘车人都可以单独选择成人票或学生票。",
            bg=SURFACE, fg=MUTED, font=("Microsoft YaHei UI", 9),
        ).pack(anchor="w", pady=(2, 4))
        tk.Label(
            right, text="还没看到联系人？点右上角「检查登录」刷新联系人和有效状态。",
            bg=SURFACE, fg=PRIMARY_DARK, font=("Microsoft YaHei UI", 9),
        ).pack(anchor="w", pady=(0, 8))
        holder = tk.Frame(right, bg=SURFACE)
        holder.pack(fill="both", expand=True)
        self.contact_canvas = tk.Canvas(
            holder, bg=SURFACE, highlightthickness=0, height=300,
        )
        scrollbar = ttk.Scrollbar(holder, orient="vertical", command=self.contact_canvas.yview)
        self.contact_canvas.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        self.contact_canvas.pack(side="left", fill="both", expand=True)
        self.contact_inner = tk.Frame(self.contact_canvas, bg=SURFACE)
        self._contact_window = self.contact_canvas.create_window(
            (0, 0), window=self.contact_inner, anchor="nw"
        )
        self.contact_inner.bind(
            "<Configure>",
            lambda event: self.contact_canvas.configure(scrollregion=self.contact_canvas.bbox("all")),
        )
        self.contact_canvas.bind(
            "<Configure>",
            lambda event: self.contact_canvas.itemconfigure(self._contact_window, width=event.width),
        )
        self.contact_canvas.bind("<Enter>", lambda event: self.contact_canvas.bind_all("<MouseWheel>", self._contact_wheel))
        self.contact_canvas.bind("<Leave>", lambda event: self.contact_canvas.unbind_all("<MouseWheel>"))

    def _build_log_tab(self):
        card = Card(self.tab_log, padding=(18, 14))
        card.pack(fill="both", expand=True)
        header = tk.Frame(card.body, bg=SURFACE)
        header.pack(fill="x", pady=(0, 8))
        title_block = tk.Frame(header, bg=SURFACE)
        title_block.pack(side="left")
        tk.Label(
            title_block, text="详细过程", bg=SURFACE, fg=TEXT,
            font=("Microsoft YaHei UI", 11, "bold"),
        ).pack(anchor="w")
        tk.Label(
            title_block, text="已脱敏并写入本机 cache/logs；日常只看「任务进度」即可。",
            bg=SURFACE, fg=MUTED, font=("Microsoft YaHei UI", 9),
        ).pack(anchor="w", pady=(2, 0))
        ttk.Button(
            header, text="清空显示", command=self._clear_log_view, style="Small.TButton",
        ).pack(side="right", padx=(6, 0))
        ttk.Button(
            header, text="打开日志文件", command=self._open_log_file, style="Small.TButton",
        ).pack(side="right", padx=(6, 0))
        ttk.Button(
            header, text="加载磁盘日志", command=self._load_log_file_tail, style="Small.TButton",
        ).pack(side="right", padx=(6, 0))
        ttk.Button(
            header, text="复制日志", command=self._copy_logs, style="SmallAccent.TButton",
        ).pack(side="right")
        self.log_box = scrolledtext.ScrolledText(
            card.body, height=18, state="disabled", font=("Consolas", 9),
            wrap="word", relief="flat", bd=0, bg="#0F172A", fg="#CBD5E1",
            insertbackground="white", selectbackground="#1E40AF", selectforeground="white",
            padx=12, pady=10, highlightthickness=0,
        )
        self.log_box.pack(fill="both", expand=True)
        self.log_box.tag_configure("error", foreground="#FCA5A5")
        self.log_box.tag_configure("warn", foreground="#FCD34D")
        self.log_box.tag_configure("success", foreground="#86EFAC")
        self.log_box.tag_configure("info", foreground="#CBD5E1")

    def _build_tasks_tab(self):
        metrics = tk.Frame(self.tab_tasks, bg=BG)
        metrics.pack(fill="x", pady=(0, 10))
        for column in range(4):
            metrics.grid_columnconfigure(column, weight=1, uniform="task_metric")
        self.metric_vars = {}
        for column, (key, caption, color) in enumerate((
            ("total", "全部任务", TEXT),
            ("active", "进行中", PRIMARY),
            ("success", "已成功", GREEN),
            ("attention", "需处理", AMBER_DARK),
        )):
            card = Card(metrics, padding=(16, 10))
            card.grid(
                row=0, column=column, sticky="ew",
                padx=(0 if column == 0 else 5, 0 if column == 3 else 5),
            )
            tk.Label(
                card.body, text=caption, bg=SURFACE, fg=MUTED,
                font=("Microsoft YaHei UI", 9, "bold"),
            ).pack(anchor="w")
            variable = tk.StringVar(value="0")
            self.metric_vars[key] = variable
            tk.Label(
                card.body, textvariable=variable, bg=SURFACE, fg=color,
                font=("Microsoft YaHei UI", 20, "bold"),
            ).pack(anchor="w", pady=(2, 0))

        policy_card = Card(self.tab_tasks, padding=(18, 11))
        policy_card.pack(fill="x", pady=(0, 10))
        policy_head = tk.Frame(policy_card.body, bg=SURFACE)
        policy_head.pack(fill="x", pady=(0, 7))
        tk.Label(
            policy_head, text="运行策略", bg=SURFACE, fg=TEXT,
            font=("Microsoft YaHei UI", 10, "bold"),
        ).pack(side="left")
        tk.Label(
            policy_head, text="低频查询；遇到限流会自动退避。", bg=SURFACE, fg=MUTED,
            font=("Microsoft YaHei UI", 9),
        ).pack(side="left", padx=(10, 0))
        controls = tk.Frame(policy_card.body, bg=SURFACE)
        controls.pack(fill="x")

        interval_group = tk.Frame(controls, bg=SURFACE)
        interval_group.pack(side="left", padx=(0, 26))
        tk.Label(
            interval_group, text="轮询间隔（秒）", bg=SURFACE, fg=TEXT_SECONDARY,
            font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(anchor="w")
        interval_row = tk.Frame(interval_group, bg=SURFACE)
        interval_row.pack(anchor="w", pady=(4, 0))
        ttk.Spinbox(
            interval_row, from_=3, to=60, textvariable=self.interval_var, width=6,
        ).pack(side="left")
        tk.Label(
            interval_row, text="最低 3 秒", bg=SURFACE, fg=MUTED,
            font=("Microsoft YaHei UI", 8),
        ).pack(side="left", padx=(7, 0))

        policy_group = tk.Frame(controls, bg=SURFACE)
        policy_group.pack(side="left", padx=(0, 26))
        tk.Label(
            policy_group, text="成功后怎么停止", bg=SURFACE, fg=TEXT_SECONDARY,
            font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(anchor="w")
        ttk.Combobox(
            policy_group, textvariable=self.success_policy_var,
            values=[SUCCESS_POLICY_LABELS[code] for code in SUCCESS_STOP_POLICIES],
            state="readonly", width=21,
        ).pack(anchor="w", pady=(4, 0))

        max_group = tk.Frame(controls, bg=SURFACE)
        max_group.pack(side="left")
        tk.Label(
            max_group, text="订单上限", bg=SURFACE, fg=TEXT_SECONDARY,
            font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(anchor="w")
        max_row = tk.Frame(max_group, bg=SURFACE)
        max_row.pack(anchor="w", pady=(4, 0))
        ttk.Spinbox(
            max_row, from_=0, to=999, textvariable=self.max_orders_var, width=5,
        ).pack(side="left")
        tk.Label(
            max_row, text="0 = 不限", bg=SURFACE, fg=MUTED,
            font=("Microsoft YaHei UI", 8),
        ).pack(side="left", padx=(7, 0))

        table_card = Card(self.tab_tasks, padding=(18, 14))
        table_card.pack(fill="both", expand=True)
        table_head = tk.Frame(table_card.body, bg=SURFACE)
        table_head.pack(fill="x", pady=(0, 8))
        title_block = tk.Frame(table_head, bg=SURFACE)
        title_block.pack(side="left")
        tk.Label(
            title_block, text="实时任务", bg=SURFACE, fg=TEXT,
            font=("Microsoft YaHei UI", 11, "bold"),
        ).pack(anchor="w")
        tk.Label(
            title_block, text="每个账号一行；可以选中一行后只停止该账号。",
            bg=SURFACE, fg=MUTED, font=("Microsoft YaHei UI", 9),
        ).pack(anchor="w", pady=(2, 0))
        self.stop_job_btn = ttk.Button(
            table_head, text="停止所选账号", style="SmallDanger.TButton",
            command=self.stop_selected_job, state="disabled",
        )
        self.stop_job_btn.pack(side="right")
        self.task_summary_var = tk.StringVar(value="尚无运行任务。")
        tk.Label(
            table_card.body, textvariable=self.task_summary_var, bg=SURFACE,
            fg=TEXT_SECONDARY, font=("Microsoft YaHei UI", 9, "bold"), anchor="w",
        ).pack(side="bottom", anchor="w", pady=(6, 0))
        holder = tk.Frame(table_card.body, bg=SURFACE)
        holder.pack(fill="both", expand=True)
        columns = ("account", "route", "date", "target", "status", "detail", "updated")
        self.task_tree = ttk.Treeview(
            holder, columns=columns, show="headings", selectmode="browse", height=7,
        )
        specs = (
            ("account", "账号", 95, "w"),
            ("route", "行程", 135, "w"),
            ("date", "乘车日期", 92, "center"),
            ("target", "车次 / 席别", 165, "w"),
            ("status", "当前状态", 92, "center"),
            ("detail", "最近信息", 235, "w"),
            ("updated", "更新时间", 72, "center"),
        )
        for key, title, width, anchor in specs:
            self.task_tree.heading(key, text=title)
            self.task_tree.column(key, width=width, minwidth=60, anchor=anchor, stretch=(key == "detail"))
        scrollbar = ttk.Scrollbar(holder, orient="vertical", command=self.task_tree.yview)
        self.task_tree.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        self.task_tree.pack(side="left", fill="both", expand=True, pady=(0, 8))
        self.task_tree.tag_configure("success", background="#F0FDF4")
        self.task_tree.tag_configure("warn", background="#FFFBEB")
        self.task_tree.tag_configure("error", background="#FEF2F2")
        self.task_tree.tag_configure("muted", background="#F8FAFC")

    def _build_accounts_tab(self):
        top_card = Card(self.tab_accounts, padding=(18, 14))
        top_card.pack(fill="x", pady=(0, 10))
        top_row = tk.Frame(top_card.body, bg=SURFACE)
        top_row.pack(fill="x")
        left = tk.Frame(top_row, bg=SURFACE)
        left.pack(side="left", fill="x", expand=True)
        tk.Label(
            left, text="登录状态", bg=SURFACE, fg=TEXT,
            font=("Microsoft YaHei UI", 11, "bold"),
        ).pack(anchor="w")
        tk.Label(
            left, textvariable=self.login_var, bg=SURFACE, fg=TEXT_SECONDARY,
            font=("Microsoft YaHei UI", 10, "bold"),
        ).pack(anchor="w", pady=(4, 0))
        tk.Label(
            left, text="登录后点右上角「检查登录」，会同时刷新每个账号的有效状态和乘车人联系人。",
            bg=SURFACE, fg=MUTED, font=("Microsoft YaHei UI", 9),
        ).pack(anchor="w", pady=(3, 0))
        self.manage_btn = ttk.Button(
            top_row, text="管理本地账号", command=self.open_account_manager, style="Soft.TButton",
        )
        self.manage_btn.pack(side="right", padx=(10, 0))

        accounts_card = Card(self.tab_accounts, padding=(18, 14))
        accounts_card.pack(fill="both", expand=True, pady=(0, 10))
        tk.Label(
            accounts_card.body, text="本次参与的账号", bg=SURFACE, fg=TEXT,
            font=("Microsoft YaHei UI", 11, "bold"),
        ).pack(anchor="w")
        tk.Label(
            accounts_card.body,
            text="想用哪个账号就勾选哪个；只想用一个时请只勾它。失效、未检查或联系人不匹配的账号会单独跳过，不影响其他有效账号。各账号可绑定独立行程。",
            bg=SURFACE, fg=MUTED, font=("Microsoft YaHei UI", 9), justify="left",
        ).pack(anchor="w", pady=(2, 10))
        self.account_inner = tk.Frame(accounts_card.body, bg=SURFACE)
        self.account_inner.pack(fill="both", expand=True)

        rules_card = Card(self.tab_accounts, padding=(18, 11))
        rules_card.pack(fill="x")
        rules_row = tk.Frame(rules_card.body, bg=SURFACE)
        rules_row.pack(fill="x")
        tk.Label(
            rules_row, text="账号规则", bg=SURFACE, fg=TEXT,
            font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(side="left", anchor="n")
        tk.Label(
            rules_row,
            text="一个 12306 账号对应一个本地账号名。登录凭证仅保存在本机；移除本地账号不会注销 12306，也不会删除订单记录。",
            bg=SURFACE, fg=MUTED, font=("Microsoft YaHei UI", 9), justify="left",
            wraplength=720,
        ).pack(side="left", padx=(14, 0), anchor="w")

    def _contact_wheel(self, event):
        delta = -1 if event.delta > 0 else 1
        self.contact_canvas.yview_scroll(delta * 3, "units")

    # ---------------- 席位、联系人渲染 ----------------

    def _render_seat_list(self):
        if "people" not in getattr(self, "_built_pages", set()):
            return
        self.seat_listbox.delete(0, "end")
        for index, seat in enumerate(self.selected_seats, 1):
            self.seat_listbox.insert("end", "%02d    %s" % (index, seat))
        available = [seat for seat in SEAT_CHOICES if seat not in self.selected_seats]
        if self.add_seat_var.get() not in available:
            self.add_seat_var.set(available[0] if available else "")
        self._update_dock_summary()

    def _add_seat(self):
        seat = self.add_seat_var.get()
        if not seat:
            return
        if seat not in SEAT_CHOICES:
            self.state_var.set("请选择要添加的席别")
            return
        if seat in self.selected_seats:
            self.state_var.set("该席别已在优先级列表中")
            return
        self.selected_seats.append(seat)
        self._render_seat_list()

    def _move_seat(self, direction: int):
        selection = self.seat_listbox.curselection()
        if not selection:
            return
        index = selection[0]
        target = index + direction
        if target < 0 or target >= len(self.selected_seats):
            return
        self.selected_seats[index], self.selected_seats[target] = (
            self.selected_seats[target], self.selected_seats[index]
        )
        self._render_seat_list()
        self.seat_listbox.selection_set(target)

    def _remove_seat(self):
        selection = self.seat_listbox.curselection()
        if not selection:
            return
        del self.selected_seats[selection[0]]
        self._render_seat_list()

    def _render_contacts(self, names=None):
        if "people" not in getattr(self, "_built_pages", set()):
            self._pending_contact_names = list(names) if names is not None else None
            return
        for child in self.contact_inner.winfo_children():
            child.destroy()
        if names is None:
            names = list(self.contact_vars)
        if not names:
            empty = tk.Frame(self.contact_inner, bg=SURFACE)
            empty.grid(row=0, column=0, sticky="ew", pady=26)
            tk.Label(
                empty, text="还没有加载联系人", bg=SURFACE, fg=TEXT,
                font=("Microsoft YaHei UI", 11, "bold"),
            ).pack()
            tk.Label(
                empty,
                text="点右上角「检查登录」。登录有效后，12306 账号里的乘车人会显示在这里。",
                bg=SURFACE, fg=MUTED, font=("Microsoft YaHei UI", 9),
                wraplength=430, justify="center",
            ).pack(pady=(5, 0))
            self.contact_canvas.yview_moveto(0)
            return
        old_selected = {name: var.get() for name, var in self.contact_vars.items()}
        old_types = {name: var.get() for name, var in self.contact_ticket_vars.items()}
        self.contact_vars = {}
        self.contact_ticket_vars = {}
        for row, name in enumerate(names):
            selected = tk.BooleanVar(value=old_selected.get(name, row == 0))
            type_var = tk.StringVar(value=old_types.get(name, "成人票"))
            self.contact_vars[name] = selected
            self.contact_ticket_vars[name] = type_var
            item = tk.Frame(
                self.contact_inner, bg=ROW_BG, highlightbackground=BORDER, highlightthickness=1,
            )
            item.grid(row=row, column=0, sticky="ew", pady=3, padx=2)
            content = tk.Frame(item, bg=ROW_BG)
            content.pack(fill="x", padx=12, pady=7)
            ttk.Checkbutton(
                content, text=name, variable=selected, style="Row.TCheckbutton",
            ).pack(side="left")
            ttk.Combobox(
                content, textvariable=type_var, values=TICKET_OPTIONS,
                state="readonly", width=13,
            ).pack(side="right")
            ttk.Label(content, text="票种", style="RowMuted.TLabel").pack(side="right", padx=(6, 4))
        self.contact_inner.columnconfigure(0, weight=1)
        self.contact_canvas.yview_moveto(0)

    # ---------------- 账号 ----------------

    def refresh_accounts(self):
        self.accounts = list_accounts()
        self.account_cookies = dict(self.accounts)
        for name in list(self.account_targets):
            if name not in self.account_cookies:
                self.account_targets.pop(name, None)
        for name, _ in self.accounts:
            self.account_vars.setdefault(name, tk.BooleanVar(value=True))
        for name in list(self.account_vars):
            if name not in self.account_cookies:
                self.account_vars.pop(name, None)
        for name in list(self.account_status):
            if name not in self.account_cookies:
                self.account_status.pop(name, None)
        for name in list(self.account_contacts):
            if name not in self.account_cookies:
                self.account_contacts.pop(name, None)

    def _render_accounts(self):
        if "accounts" not in getattr(self, "_built_pages", set()):
            return
        for child in self.account_inner.winfo_children():
            child.destroy()
        self.account_btns = {}
        if not self.accounts:
            empty = tk.Frame(self.account_inner, bg=SURFACE)
            empty.pack(pady=26)
            tk.Label(
                empty, text="还没有登录账号", bg=SURFACE, fg=TEXT,
                font=("Microsoft YaHei UI", 12, "bold"),
            ).pack()
            tk.Label(
                empty,
                text="先点右上角「扫码登录」，用 12306 App 扫码并确认；登录成功后会自动检查登录状态。",
                bg=SURFACE, fg=MUTED, font=("Microsoft YaHei UI", 9),
                wraplength=440, justify="center",
            ).pack(pady=(5, 12))
            ttk.Button(
                empty, text="立即扫码登录", command=self.open_qr_dialog, style="Accent.TButton",
            ).pack()
            return
        status_colors = {
            "有效": (GREEN_SOFT, GREEN_DARK),
            "失效": (RED_SOFT, RED_DARK),
            "检查失败": (RED_SOFT, RED_DARK),
        }
        for name, _ in self.accounts:
            status = self.account_status.get(name, "未检查")
            var = self.account_vars.setdefault(name, tk.BooleanVar(value=True))
            row = tk.Frame(
                self.account_inner, bg=ROW_BG, highlightbackground=BORDER, highlightthickness=1,
            )
            row.pack(fill="x", pady=4)
            content = tk.Frame(row, bg=ROW_BG)
            content.pack(fill="x", padx=12, pady=9)
            actions = tk.Frame(content, bg=ROW_BG)
            actions.pack(side="right", padx=(10, 0))
            info = tk.Frame(content, bg=ROW_BG)
            info.pack(side="left", fill="x", expand=True)
            top_line = tk.Frame(info, bg=ROW_BG)
            top_line.pack(anchor="w", fill="x")
            btn = ttk.Checkbutton(
                top_line, text=name, variable=var, style="Account.TCheckbutton",
            )
            btn.pack(side="left")
            self.account_btns[name] = btn
            badge_bg, badge_fg = status_colors.get(status, ("#F1F5F9", MUTED))
            tk.Label(
                top_line, text=status, bg=badge_bg, fg=badge_fg,
                font=("Microsoft YaHei UI", 8, "bold"), padx=8, pady=2,
            ).pack(side="left", padx=(8, 0))
            bound = self.account_targets.get(name)
            if bound is not None:
                tk.Label(
                    info, text="独立行程：" + _target_binding_summary(bound),
                    bg=ROW_BG, fg=MUTED, font=("Microsoft YaHei UI", 9),
                    anchor="w", justify="left", wraplength=470,
                ).pack(anchor="w", padx=(24, 0), pady=(4, 0))
                ttk.Button(
                    actions, text="载入", style="Small.TButton",
                    command=lambda account=name: self.load_account_target(account),
                ).pack(side="left", padx=(4, 0))
                ttk.Button(
                    actions, text="重新绑定当前", style="Small.TButton",
                    command=lambda account=name: self.bind_current_target(account),
                ).pack(side="left", padx=(4, 0))
                ttk.Button(
                    actions, text="解除绑定", style="SmallDanger.TButton",
                    command=lambda account=name: self.unbind_account_target(account),
                ).pack(side="left", padx=(4, 0))
            else:
                tk.Label(
                    info, text="使用主界面当前行程（未单独绑定）",
                    bg=ROW_BG, fg=MUTED, font=("Microsoft YaHei UI", 9), anchor="w",
                ).pack(anchor="w", padx=(24, 0), pady=(4, 0))
                ttk.Button(
                    actions, text="绑定当前行程", style="SmallAccent.TButton",
                    command=lambda account=name: self.bind_current_target(account),
                ).pack(side="left")

    # ---------------- 事件泵 ----------------

    def _drain_events(self):
        if getattr(self, "_shutdown_done", False):
            return
        try:
            self._drain_events_once()
        except Exception:
            try:
                self._log.exception("事件分发异常（已自动恢复调度）")
            except Exception:
                pass
        finally:
            if not getattr(self, "_shutdown_done", False):
                try:
                    self.after(120, self._drain_events)
                except tk.TclError:
                    pass

    def _drain_events_once(self):
        if self._shutdown_done:
            return
        log_lines = []
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "log":
                    log_lines.append(str(payload))
                elif kind == "contacts":
                    self._render_contacts(payload)
                elif kind == "login_check_done":
                    self._on_login_check_done(payload)
                elif kind == "task_status":
                    self._on_task_status(payload)
                elif kind == "preview_done":
                    self._on_preview_done(payload)
                elif kind == "preview_progress":
                    self._on_preview_progress(payload)
                elif kind == "notify_test_done":
                    self._on_notify_test_done(payload)
                elif kind == "candidate_checkup_done":
                    self._on_candidate_checkup_done(payload)
                elif kind == "candidate_checkup_progress":
                    self._on_candidate_checkup_progress(payload)
                elif kind == "tray_action":
                    self._on_tray_action(payload)
                elif kind == "job_result":
                    self._on_job_result(*payload)
        except queue.Empty:
            pass
        if log_lines:
            self._append_log_lines(log_lines)

    def _append_log(self, line: str):
        self._append_log_lines([str(line)])

    def _append_log_lines(self, lines):
        if not lines:
            return
        # 非当前日志页只缓存文本，不操作 Text 控件；切到日志页时再一次性刷新。
        if (getattr(self, "_current_page", "") != "log"
                or "log" not in getattr(self, "_built_pages", set())):
            buffer = getattr(self, "_log_buffer", None)
            if buffer is None:
                self._log_buffer = []
                buffer = self._log_buffer
            buffer.extend(lines)
            if len(buffer) > 2000:
                del buffer[:-2000]
            return
        self._insert_log_lines(lines)

    def _insert_log_lines(self, lines):
        if not hasattr(self, "log_box"):
            return

        def tag_for(line):
            upper = line.upper()
            if any(word in line for word in ("失败", "异常", "失效", "错误")) or " ERROR " in upper:
                return "error"
            if any(word in line for word in ("待核对", "警告", "退避", "重试")) or " WARNING " in upper:
                return "warn"
            if any(word in line for word in ("成功", "有效", "通过")):
                return "success"
            return "info"

        try:
            self.log_box.configure(state="normal")
            for line in lines:
                self.log_box.insert("end", line + "\n", tag_for(line))
            # 限制历史行数，避免长时间运行后 Text 越来越大。
            line_count = int(self.log_box.index("end-1c").split(".")[0])
            if line_count > 1200:
                self.log_box.delete("1.0", "%d.0" % (line_count - 1000))
            self.log_box.see("end")
            self.log_box.configure(state="disabled")
        except tk.TclError:
            pass

    def _flush_log_buffer(self):
        buffer = getattr(self, "_log_buffer", None)
        if not buffer:
            return
        lines = list(buffer)
        self._log_buffer = []
        self._insert_log_lines(lines)

    def _disk_log_path(self):
        return os.path.join(getattr(self, "_log_dir", LOG_DIR), "ticket12306.log")

    def _load_log_file_tail(self, max_lines: int = 600):
        """从磁盘日志加载最近若干行到界面，用于弥补重启/界面缓冲丢失。"""
        path = self._disk_log_path()
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                lines = fh.readlines()[-max(1, int(max_lines)):]
        except Exception as exc:
            self.log("读取磁盘日志失败：%s" % redact_text(str(exc)))
            return
        if "log" not in getattr(self, "_built_pages", set()):
            self._ensure_page("log")
        if not hasattr(self, "log_box"):
            return
        self.log_box.configure(state="normal")
        self.log_box.delete("1.0", "end")
        self.log_box.configure(state="disabled")
        self._insert_log_lines([line.rstrip("\r\n") for line in lines])
        self.state_var.set("已从磁盘日志加载最近 %d 行（%s）" % (len(lines), path))

    def _open_log_file(self):
        path = self._disk_log_path()
        try:
            if hasattr(os, "startfile"):
                os.startfile(path)
            else:
                webbrowser.open("file://" + path)
        except Exception as exc:
            self.log("打开日志文件失败：%s" % redact_text(str(exc)))

    def _copy_logs(self):
        if not hasattr(self, "log_box"):
            return
        text = self.log_box.get("1.0", "end-1c")
        self.clipboard_clear()
        self.clipboard_append(text)
        if not self._is_busy():
            self.state_var.set("已复制运行日志到剪贴板")

    def _clear_log_view(self):
        if not hasattr(self, "log_box"):
            return
        self.log_box.configure(state="normal")
        self.log_box.delete("1.0", "end")
        self.log_box.configure(state="disabled")

    def log(self, message: str, account: str = ""):
        self._log.info(message, extra={"account": account_prefix(account)})

    # ---------------- 扫码与登录检查 ----------------

    def open_notify_settings(self):
        dialog = getattr(self, "_notify_dialog", None)
        if dialog is not None and dialog.winfo_exists():
            dialog.lift()
            dialog.focus_set()
            return
        self._notify_dialog = NotifySettingsDialog(self)

    def _on_notify_test_done(self, payload):
        failures = list(payload[0] or []) if payload else []
        dialog = getattr(self, "_notify_dialog", None)
        if dialog is not None and dialog.winfo_exists():
            dialog.on_test_done(failures)
        if failures:
            self.log("通知测试：部分渠道失败（%s），请检查配置或凭据" % "、".join(failures))
        else:
            self.log("通知测试已发送，请检查手机是否收到测试消息")

    @staticmethod
    def _first_station_name(text: str) -> str:
        value = str(text or "").strip()
        parts = [p.strip() for p in re.split(r"[,，、;；/|\s]+", value) if p.strip()]
        if len(parts) > 1:
            return parts[0]
        if re.search(r"[和或]", value):
            return re.split(r"[和或]", value)[0].strip()
        return value

    def open_official_waitlist(self):
        """打开 12306 官方查询页；无直接余票时由用户在官方页提交候补。"""
        frm = self._first_station_name(self.from_var.get())
        to = self._first_station_name(self.to_var.get())
        date_text = str(self.date_var.get() or "").strip()
        try:
            frm_code = code_of(frm, self.stations)
            to_code = code_of(to, self.stations)
        except Exception as exc:
            messagebox.showwarning("官方候补", "请先填写有效的出发站和到达站：%s" % redact_text(str(exc)), parent=self)
            return
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", date_text):
            messagebox.showwarning("官方候补", "请先填写有效的乘车日期（YYYY-MM-DD）。", parent=self)
            return
        url = (
            "https://kyfw.12306.cn/otn/leftTicket/init?linktypeid=dc"
            "&fs=%s,%s&ts=%s,%s&date=%s&flag=N,N,Y"
            % (quote(frm), frm_code, quote(to), to_code, date_text)
        )
        webbrowser.open(url)
        self.log("已打开 12306 官方查询页：%s→%s %s；无直接余票时请在官方页点击候补" % (frm, to, date_text))

    def open_order_review(self):
        dialog = getattr(self, "_order_review_dialog", None)
        if dialog is not None and dialog.winfo_exists():
            dialog.lift()
            dialog.focus_set()
            dialog._records = dialog._load_records(None)
            dialog._build_body()
            return
        self._order_review_dialog = OrderReviewDialog(self, self.journal)

    def open_candidate_plan(self):
        try:
            target, _interval = self._collect(MODE_WATCH)
        except Exception as exc:
            messagebox.showwarning("候选组合 / 条件体检", "当前行程条件无法构建：%s" % redact_text(str(exc)), parent=self)
            return
        sale_cfg = getattr(self, "sale_cfg", {}) or {}
        CandidatePlanDialog(
            self, target,
            sale_date=str(sale_cfg.get("sale_date", "") or ""),
            sale_time=str(sale_cfg.get("sale_time", "") or ""),
            now=datetime.datetime.now(),
        )

    def start_candidate_checkup(self, dialog):
        chosen = self._chosen_accounts()
        if not chosen:
            messagebox.showwarning(
                "还没有可用账号",
                "请先点右上角「扫码登录」，登录并勾选一个账号后再进行只读查询体检。",
                parent=dialog,
            )
            return
        _account, cookie = chosen[0]
        target = dialog.target
        time_mode_var = getattr(self, "time_mode_var", None)
        time_mode = time_mode_var.get() if time_mode_var is not None else "exact"
        if self._task_registry.active_count("checkup") > 0:
            dialog.set_readonly_result({}, "上一次只读查询体检仍在后台收尾，请稍候再试")
            self.log("上一次只读查询体检仍在后台收尾，本次暂不发起新体检（避免线程堆积）")
            return
        self._candidate_checkup_dialog = dialog
        dialog.set_checking()
        self._candidate_checkup_generation = int(
            getattr(self, "_candidate_checkup_generation", 0) or 0
        ) + 1
        generation = self._candidate_checkup_generation
        task = self._task_registry.start("checkup", generation, label="只读查询体检")
        if task is None:
            dialog.set_readonly_result({}, "上一次只读查询体检仍在后台收尾，请稍候再试")
            self.log("只读查询体检并发已达上限，本次未发起")
            return
        self._candidate_checkup_task = task
        budget_ms = route_budget_ms(len(target.route_options()))
        self._candidate_checkup_budget_seconds = round(budget_ms / 1000.0, 1)

        def progress(text):
            self.events.put(("candidate_checkup_progress", (generation, text)))

        def worker():
            try:
                result = run_readonly_check(
                    target, cookie, time_mode=time_mode,
                    progress=progress, cancel_event=task.cancel_event,
                )
                if task.cancelled:
                    return
                self.events.put(("candidate_checkup_done", (dialog, result, "", generation)))
            except ReadonlyCheckCancelled:
                return
            except AuthExpired as exc:
                self.events.put(("candidate_checkup_done", (dialog, None, "登录态失效：" + redact_text(exc), generation)))
            except Exception as exc:
                self.events.put(("candidate_checkup_done", (dialog, None, "查询失败：" + redact_text(exc), generation)))
            finally:
                task.finish()
        threading.Thread(target=worker, name="ticket-candidate-checkup", daemon=True).start()
        self._arm_watchdog("_candidate_checkup_watchdog", budget_ms, self._candidate_checkup_timeout)

    def _on_candidate_checkup_progress(self, payload):
        generation, text = payload
        if generation != getattr(self, "_candidate_checkup_generation", None):
            return
        task = self.__dict__.get("_candidate_checkup_task")
        if task is not None and getattr(task, "generation", None) == generation:
            task.heartbeat(str(text))
            self._candidate_checkup_budget_seconds = round(HEARTBEAT_GRACE_MS / 1000.0, 1)
            self._arm_watchdog(
                "_candidate_checkup_watchdog", HEARTBEAT_GRACE_MS, self._candidate_checkup_timeout,
            )
        dialog = self.__dict__.get("_candidate_checkup_dialog")
        try:
            if dialog is not None and dialog.winfo_exists():
                dialog.set_checking("只读查询体检：%s" % text)
        except Exception:
            pass

    def _candidate_checkup_timeout(self):
        self._candidate_checkup_watchdog = None
        old_generation = int(getattr(self, "_candidate_checkup_generation", 0) or 0)
        self._task_registry.cancel("checkup", old_generation)
        self._candidate_checkup_task = None
        self._candidate_checkup_generation = int(
            getattr(self, "_candidate_checkup_generation", 0) or 0
        ) + 1
        seconds = getattr(self, "_candidate_checkup_budget_seconds", 30.0)
        dialog = getattr(self, "_candidate_checkup_dialog", None)
        try:
            if dialog is not None and dialog.winfo_exists():
                dialog.set_readonly_result(
                    {},
                    "只读查询体检超时（%g 秒），已解除界面等待；后台旧查询正在收尾，完成前暂不能重试" % seconds,
                )
        except Exception:
            pass
        self.log(
            "只读查询体检超时（%g 秒），已解除界面等待；已请求取消后台查询并关闭会话，旧结果将被忽略" % seconds
        )

    def _on_candidate_checkup_done(self, payload):
        dialog, result, error = payload[:3]
        generation = payload[3] if len(payload) > 3 else None
        if generation is not None and generation != getattr(self, "_candidate_checkup_generation", generation):
            return
        self._cancel_watchdog("_candidate_checkup_watchdog")
        self._candidate_checkup_task = None
        try:
            exists = dialog is not None and dialog.winfo_exists()
        except Exception:
            exists = False
        if exists:
            try:
                dialog.set_readonly_result(result or {}, error)
            except Exception as exc:
                self.log("更新只读查询体检界面失败：%s" % redact_text(str(exc)))
        if error:
            self.log("只读查询体检失败：%s" % error)
        elif result:
            self.log(
                "只读查询体检完成：站对 %d 个，去重车次 %d，可购 %d，可候补 %d"
                % (
                    int(result.get("route_requests", 0) or 0),
                    int(result.get("unique_rows", 0) or 0),
                    int(result.get("direct_matches", 0) or 0),
                    int(result.get("waitlist_matches", 0) or 0),
                )
            )

    def open_qr_dialog(self):
        if self._is_busy():
            messagebox.showinfo("提示", "请先等待当前任务、预览或登录检查结束", parent=self)
            return
        if self._qr_dialog is not None and self._qr_dialog.winfo_exists():
            self._qr_dialog.lift()
            return
        default = "账号%d" % (len(self.accounts) + 1)
        name = simpledialog.askstring(
            "扫码登录", "给这个本地账号起个名字\n（每个 12306 账号只能绑定一个本地账号）",
            initialvalue=default, parent=self,
        )
        if not name or not name.strip():
            return
        clean = safe_account_name(name.strip())
        self.log("打开扫码登录窗口：%s" % clean)
        self._qr_dialog = QrDialog(self, clean)

    def on_qr_success(self, name: str):
        self.refresh_accounts()
        self._update_controls()
        self._render_accounts()
        self.log("账号「%s」已保存，开始检查登录态 ..." % name)
        self.check_login()

    def on_accounts_changed(self):
        self.refresh_accounts()
        self._update_controls()
        self._render_accounts()

    def open_account_manager(self):
        if self._is_busy():
            messagebox.showinfo("提示", "请先等待当前任务、预览或登录检查结束", parent=self)
            return
        if self._account_dialog is not None and self._account_dialog.winfo_exists():
            self._account_dialog.lift()
            return
        self._account_dialog = AccountManagerDialog(self)

    def check_login(self):
        if self._is_busy() and not self._checking_login:
            return
        if self._checking_login:
            return
        if not self.account_cookies:
            self.log("没有账号 Cookie，请先点「扫码登录」")
            self.login_var.set("登录态：无账号")
            return
        if self._task_registry.active_count("login_check") > 0:
            self.log("上一次登录检查仍在后台收尾，本次暂不发起新检查（避免线程堆积）")
            self.state_var.set("上一次登录检查仍在后台收尾，请稍候再试")
            return
        self._checking_login = True
        self._login_check_generation = int(getattr(self, "_login_check_generation", 0) or 0) + 1
        generation = self._login_check_generation
        task = self._task_registry.start("login_check", generation, label="登录检查")
        if task is None:
            self._checking_login = False
            self.log("登录检查并发已达上限，本次未发起")
            self.state_var.set("上一次登录检查仍在后台收尾，请稍候再试")
            return
        self._login_check_task = task
        budget_ms = account_budget_ms(len(self.account_cookies))
        self._login_check_budget_seconds = round(budget_ms / 1000.0, 1)
        self._update_controls()
        self.state_var.set("正在检查账号登录态与联系人 ...")
        self.log("开始检查 %d 个账号的登录态 ..." % len(self.account_cookies))
        accounts = list(self.account_cookies.items())
        threading.Thread(
            target=self._check_login_worker, args=(accounts, generation, task),
            name="ticket-login-check", daemon=True,
        ).start()
        self._arm_watchdog("_login_check_watchdog", budget_ms, self._login_check_timeout)

    def _arm_watchdog(self, attr, delay, callback):
        try:
            old = getattr(self, attr, None)
            if old is not None:
                self.after_cancel(old)
            setattr(self, attr, self.after(delay, callback))
        except tk.TclError:
            setattr(self, attr, None)

    def _cancel_watchdog(self, attr):
        try:
            job = getattr(self, attr, None)
            if job is not None:
                self.after_cancel(job)
        except tk.TclError:
            pass
        setattr(self, attr, None)

    def _login_check_timeout(self):
        self._login_check_watchdog = None
        if not getattr(self, "_checking_login", False):
            return
        self._checking_login = False
        old_generation = int(getattr(self, "_login_check_generation", 0) or 0)
        self._task_registry.cancel("login_check", old_generation)
        self._login_check_task = None
        self._login_check_generation = old_generation + 1
        seconds = getattr(self, "_login_check_budget_seconds", 30.0)
        self._update_controls()
        self.state_var.set(
            "检查登录超时（%g 秒），已解除界面等待；后台旧检查正在收尾，完成前暂不能重试" % seconds
        )
        self.log(
            "检查登录超时（%g 秒），已解除界面等待；已请求取消后台旧检查，旧结果将被忽略" % seconds
        )

    def _check_login_worker(self, accounts, generation=None, task=None):
        statuses: dict[str, str] = {}
        contacts_by_account: dict[str, list[str]] = {}
        names_union: list[str] = []
        ok = 0
        try:
            for name, cookie in accounts:
                if task is not None and task.cancelled:
                    return
                try:
                    logged, names = verify_cookie(cookie)
                except AuthExpired:
                    logged, names = False, []
                except Exception as exc:
                    self.log("检查失败：%s" % redact_text(exc), account=name)
                    statuses[name] = "检查失败"
                    contacts_by_account[name] = []
                    continue
                statuses[name] = "有效" if logged else "失效"
                contacts_by_account[name] = list(names) if logged else []
                if logged:
                    ok += 1
                    for contact_name in names:
                        if contact_name not in names_union:
                            names_union.append(contact_name)
                    self.log("登录有效，联系人 %d 人" % len(names), account=name)
                    try:
                        resolve_account_identity(name, cookie)
                    except Exception as exc:
                        self.log("暂时无法确认 12306 账号唯一标识：%s" % redact_text(exc), account=name)
                else:
                    self.log("登录态失效，请扫码登录覆盖 Cookie", account=name)
        finally:
            if task is not None:
                task.finish()
        if task is not None and task.cancelled:
            return
        valid_names = {name for name, status in statuses.items() if status == "有效"}
        archived = []
        try:
            archived = quarantine_duplicate_accounts(valid_names)
        except Exception as exc:
            self.log("整理重复本地账号失败：%s" % redact_text(exc))
        for duplicate_name, kept_name, backup_dir in archived:
            old_status = statuses.pop(duplicate_name, None)
            contacts_by_account.pop(duplicate_name, None)
            if old_status == "有效":
                ok = max(0, ok - 1)
            self.log(
                "发现同一个 12306 账号被保存了多次：保留「%s」，重复本地账号「%s」已移入备份 %s"
                % (kept_name, duplicate_name, backup_dir)
            )
        self.events.put((
            "login_check_done",
            (statuses, names_union, ok, len(statuses), len(archived), contacts_by_account, generation),
        ))

    def _on_login_check_done(self, payload):
        generation = payload[6] if len(payload) > 6 else None
        if generation is not None and generation != getattr(self, "_login_check_generation", generation):
            return
        self._cancel_watchdog("_login_check_watchdog")
        self._login_check_task = None
        statuses, names_union, ok, total = payload[:4]
        archived_count = payload[4] if len(payload) > 4 else 0
        if len(payload) > 5 and isinstance(payload[5], dict):
            self.account_contacts = {
                name: list(names) for name, names in payload[5].items()
                if name in self.account_cookies
            }
        self.refresh_accounts()
        self.account_status.update(statuses)
        self._render_accounts()
        self._render_contacts(names_union)
        self.login_var.set("登录态：%d/%d 个账号有效" % (ok, total))
        if archived_count:
            self.state_var.set(
                "登录检查完成；已归档 %d 个重复本地账号，可在「席别与乘车人」中逐人选择票种"
                % archived_count
            )
        else:
            self.state_var.set("登录检查完成，可在「席别与乘车人」中逐人选择票种")
        self._checking_login = False
        self._update_controls()
        if self._close_when_done and not self._running:
            self._shutdown()

    # ---------------- 选票偏好 ----------------

    def _collect(self, mode: str):
        return _build_target(
            self._preference_snapshot(), self.stations, mode,
            alias_rules=self.station_alias_rules,
        )

    def _build_target_for_account(self, name: str, mode: str, base_snapshot=None):
        bound = self.account_targets.get(name)
        if bound is not None:
            snapshot = dict(bound)
            # 轮询间隔和开售节奏由主界面统一控制，避免同一次运行出现不一致的时钟策略。
            snapshot["interval"] = self.interval_var.get().strip()
            snapshot["sale_date"] = str(self.sale_cfg.get("sale_date", "") or "")
            snapshot["sale_time"] = str(self.sale_cfg.get("sale_time", "") or "")
            snapshot["presale_days"] = int(self.sale_cfg.get("presale_days", 15) or 15)
        else:
            snapshot = base_snapshot if base_snapshot is not None else self._preference_snapshot()
        target, _ = _build_target(
            snapshot, self.stations, mode, alias_rules=self.station_alias_rules
        )
        return target

    def _preference_snapshot(self, *, include_bindings: bool = True) -> dict:
        success_policy = SUCCESS_POLICY_CODES.get(
            self.success_policy_var.get(), SUCCESS_STOP_GROUP
        )
        try:
            max_orders = int(self.max_orders_var.get())
            if not (0 <= max_orders <= 999):
                raise ValueError
        except (TypeError, ValueError):
            max_orders = int(self.prefs.get("max_orders", 0) or 0)
        snapshot = {
            "from_station": self.from_var.get().strip(),
            "to_station": self.to_var.get().strip(),
            "train_date": self.date_var.get().strip(),
            "trains": self.trains_var.get().strip(),
            "exclude_trains": self.exclude_var.get().strip(),
            "seats": list(self.selected_seats),
            "depart_from": self.depart_from_var.get().strip(),
            "depart_to": self.depart_to_var.get().strip(),
            "arrive_from": self.arrive_from_var.get().strip(),
            "arrive_to": self.arrive_to_var.get().strip(),
            "time_mode": self.time_mode_var.get(),
            "depart_enabled": bool(self.depart_enabled_var.get()),
            "arrive_enabled": bool(self.arrive_enabled_var.get()),
            "depart_at": self.depart_at_var.get().strip(),
            "arrive_at": self.arrive_at_var.get().strip(),
            "depart_tolerance": self._tolerance_minutes(self.depart_tolerance_var),
            "arrive_tolerance": self._tolerance_minutes(self.arrive_tolerance_var),
            "selected_passengers": [
                name for name, var in self.contact_vars.items() if var.get()
            ],
            "passenger_ticket_labels": {
                name: self.contact_ticket_vars[name].get()
                for name, var in self.contact_vars.items()
                if var.get() and name in self.contact_ticket_vars
            },
            "train_types": [c for c in TRAIN_TYPE_CODES if self.train_type_vars[c].get()],
            "sort_by": SORT_LABEL_TO_CODE.get(self.sort_var.get(), "departure_asc"),
            "interval": self.interval_var.get().strip(),
            "stop_on_success": success_policy != SUCCESS_STOP_NONE,
            "success_policy": success_policy,
            "max_orders": max_orders,
            "sale_date": str(self.sale_cfg.get("sale_date", "") or ""),
            "sale_time": self.sale_cfg["sale_time"],
            "presale_days": int(self.sale_cfg["presale_days"]),
            "sale_lead_seconds": float(self.sale_cfg["sale_lead_seconds"]),
            "sale_window_seconds": float(self.sale_cfg["sale_window_seconds"]),
            "sale_interval": float(self.sale_cfg["sale_interval"]),
        }
        if include_bindings:
            snapshot["account_targets"] = self.account_targets
        return snapshot

    def _save_preferences(self):
        try:
            save_ui_preferences(self._preference_snapshot())
        except Exception as exc:
            self.log("保存界面偏好失败：%s" % redact_text(exc))

    def _chosen_accounts(self) -> list[tuple[str, str]]:
        return [
            (name, self.account_cookies[name])
            for name, var in self.account_vars.items()
            if var.get() and name in self.account_cookies
        ]

    def bind_current_target(self, name: str):
        if self._is_busy():
            messagebox.showinfo("提示", "请先等待当前任务、预览或登录检查结束", parent=self)
            return
        if name not in self.account_cookies:
            return
        snapshot = self._preference_snapshot(include_bindings=False)
        try:
            _build_target(
                snapshot, self.stations, MODE_BUY, alias_rules=self.station_alias_rules
            )
        except ValueError as exc:
            messagebox.showwarning("当前行程需调整", str(exc), parent=self)
            return
        self.account_targets[name] = snapshot
        self._save_preferences()
        self._render_accounts()
        brief = _target_binding_summary(snapshot)
        self.log("已将当前行程绑定到本地账号「%s」：%s" % (name, brief))
        self.state_var.set("账号「%s」已绑定独立行程：%s" % (name, brief))

    def unbind_account_target(self, name: str):
        if self._is_busy():
            messagebox.showinfo("提示", "请先等待当前任务、预览或登录检查结束", parent=self)
            return
        if name not in self.account_targets:
            return
        self.account_targets.pop(name, None)
        self._save_preferences()
        self._render_accounts()
        self.log("已解除本地账号「%s」的独立行程绑定，之后跟随主界面行程" % name)
        self.state_var.set("账号「%s」已改回使用主界面行程" % name)

    def _apply_snapshot_to_ui(self, snapshot: dict) -> list[str]:
        def set_text(variable, key):
            value = snapshot.get(key)
            if isinstance(value, str):
                variable.set(value.strip())

        set_text(self.from_var, "from_station")
        set_text(self.to_var, "to_station")
        set_text(self.date_var, "train_date")
        set_text(self.trains_var, "trains")
        set_text(self.exclude_var, "exclude_trains")

        raw_seats = snapshot.get("seats")
        if isinstance(raw_seats, list):
            seats = []
            for seat in raw_seats:
                if isinstance(seat, str) and seat in SEAT_CHOICES and seat not in seats:
                    seats.append(seat)
            if seats:
                self.selected_seats = seats
                self._render_seat_list()

        time_mode = snapshot.get("time_mode")
        if time_mode in ("exact", "range"):
            self.time_mode_var.set(time_mode)
        for key, attr in (
            ("depart_enabled", "depart_enabled_var"),
            ("arrive_enabled", "arrive_enabled_var"),
        ):
            value = snapshot.get(key)
            if isinstance(value, bool):
                getattr(self, attr).set(value)
        for key, attr in (
            ("depart_at", "depart_at_var"), ("arrive_at", "arrive_at_var"),
        ):
            value = _valid_clock(snapshot.get(key))
            if value:
                getattr(self, attr).set(value)
        for key, attr in (
            ("depart_tolerance", "depart_tolerance_var"),
            ("arrive_tolerance", "arrive_tolerance_var"),
        ):
            minutes = snapshot.get(key)
            if isinstance(minutes, int) and not isinstance(minutes, bool) and minutes in TOLERANCE_LABELS:
                getattr(self, attr).set(TOLERANCE_LABELS[minutes])
        for key, attr in (
            ("depart_from", "depart_from_var"), ("depart_to", "depart_to_var"),
            ("arrive_from", "arrive_from_var"), ("arrive_to", "arrive_to_var"),
        ):
            value = _valid_clock(snapshot.get(key))
            if value:
                getattr(self, attr).set(value)

        raw_types = snapshot.get("train_types")
        if isinstance(raw_types, list):
            selected_types = {item for item in raw_types if isinstance(item, str)}
            if selected_types:
                for code in TRAIN_TYPE_CODES:
                    self.train_type_vars[code].set(code in selected_types)
        sort_by = snapshot.get("sort_by")
        if sort_by in TRAIN_SORT_LABELS:
            self.sort_var.set(TRAIN_SORT_LABELS[sort_by])

        raw_passengers = snapshot.get("selected_passengers")
        selected = {
            str(item).strip()
            for item in (raw_passengers if isinstance(raw_passengers, list) else [])
            if str(item).strip()
        }
        labels = snapshot.get("passenger_ticket_labels")
        labels = labels if isinstance(labels, dict) else {}
        for passenger, variable in self.contact_vars.items():
            variable.set(passenger in selected)
            label = labels.get(passenger)
            if label in TICKET_OPTIONS and passenger in self.contact_ticket_vars:
                self.contact_ticket_vars[passenger].set(label)
        missing = sorted(name for name in selected if name not in self.contact_vars)
        self._on_time_mode_change()
        return missing

    def load_account_target(self, name: str):
        if self._is_busy():
            messagebox.showinfo("提示", "请先等待当前任务、预览或登录检查结束", parent=self)
            return
        snapshot = self.account_targets.get(name)
        if snapshot is None:
            return
        missing = self._apply_snapshot_to_ui(snapshot)
        brief = _target_binding_summary(snapshot)
        self.log("已将账号「%s」的绑定行程载入主界面：%s" % (name, brief))
        if missing:
            message = (
                "已载入行程，但以下乘车人尚未出现在当前联系人列表：%s。"
                "请先点「检查登录并读取联系人」后再确认；直接重新绑定会以当前勾选为准。"
                % "、".join(missing)
            )
            self.log("账号「%s」的绑定行程缺少联系人：%s" % (name, "、".join(missing)))
            self.state_var.set("已载入行程；部分乘车人尚未加载，请检查登录")
            messagebox.showwarning("部分乘车人尚未加载", message, parent=self)
        else:
            self.state_var.set("已载入账号「%s」的绑定行程；修改后点「重新绑定当前」保存" % name)

    def open_date_picker(self):
        if self._is_busy():
            messagebox.showinfo("提示", "请先等待当前任务、预览或登录检查结束", parent=self)
            return
        if self._date_dialog is not None:
            self._date_dialog.lift()
            return
        initial = datetime.date.today()
        try:
            parsed = datetime.datetime.strptime(self.date_var.get().strip(), "%Y-%m-%d").date()
            if parsed >= initial:
                initial = parsed
        except ValueError:
            pass
        self._date_dialog = CalendarDialog(self, initial)

    def open_sale_mode(self):
        if self._is_busy():
            messagebox.showinfo("提示", "请先等待当前任务、预览或登录检查结束", parent=self)
            return
        if self._sale_dialog is not None:
            self._sale_dialog.lift()
            return
        chosen = self._chosen_accounts()
        if not chosen:
            messagebox.showwarning(
                "还没有可用账号",
                "请先点右上角「扫码登录」，登录并勾选要参与的账号后再使用开售抢票。",
                parent=self,
            )
            return
        base_snapshot = self._preference_snapshot()
        try:
            target = self._build_target_for_account(chosen[0][0], MODE_SALE, base_snapshot)
            for name, _ in chosen[1:]:
                self._build_target_for_account(name, MODE_SALE, base_snapshot)
        except ValueError as exc:
            messagebox.showwarning("开售条件需调整", str(exc), parent=self)
            return
        self._save_preferences()
        self._sale_dialog = SaleModeDialog(self, target)

    # ---------------- 场景方案库 / 预约启动 ----------------

    def open_scenario_library(self):
        dialog = self.__dict__.get("_scenario_dialog")
        if dialog is not None and dialog.winfo_exists():
            dialog.lift()
            dialog.focus_set()
            return
        self._scenario_dialog = ScenarioDialog(self)

    def _apply_scenario_record(self, record: dict) -> list[str]:
        """把方案快照 + 开售节奏应用到主界面；返回当前联系人列表中缺失的乘车人。"""
        snapshot = dict(record.get("snapshot") or {})
        missing = self._apply_snapshot_to_ui(snapshot)
        try:
            self.interval_var.set(str(snapshot.get("interval", "4") or "4"))
            policy_code = snapshot.get("success_policy", SUCCESS_STOP_GROUP)
            self.success_policy_var.set(
                SUCCESS_POLICY_LABELS.get(policy_code, SUCCESS_POLICY_LABELS[SUCCESS_STOP_GROUP])
            )
            self.max_orders_var.set(str(snapshot.get("max_orders", 0) or 0))
        except (tk.TclError, ValueError):
            pass
        sale_time = str(record.get("sale_time") or snapshot.get("sale_time") or "08:00")
        sale_date = str(record.get("sale_date") or snapshot.get("sale_date") or "")
        try:
            presale_days = int(record.get("presale_days", snapshot.get("presale_days", 15)) or 15)
        except (TypeError, ValueError):
            presale_days = 15
        self.sale_cfg.update({
            "sale_date": sale_date,
            "sale_time": sale_time,
            "presale_days": presale_days,
            "sale_lead_seconds": float(snapshot.get("sale_lead_seconds", self.sale_cfg.get("sale_lead_seconds", 20)) or 20),
            "sale_window_seconds": float(snapshot.get("sale_window_seconds", self.sale_cfg.get("sale_window_seconds", 180)) or 180),
            "sale_interval": float(snapshot.get("sale_interval", self.sale_cfg.get("sale_interval", 3.0)) or 3.0),
        })
        self._update_dock_summary()
        return missing

    def save_scenario(
        self, name: str, *, sale_date: str = "", sale_time: str = "08:00",
        lead_minutes=3, auto_start: bool = False, auto_mode: str = "sale",
    ) -> dict:
        snapshot = self._preference_snapshot(include_bindings=False)
        if auto_start and auto_mode == "sale" and not snapshot.get("selected_passengers"):
            raise ValueError(
                "预约开售抢票前必须至少勾选一位乘车人：请先到「席别与乘车人」检查登录并勾选乘车人，再保存方案"
            )
        try:
            _build_target(
                snapshot, self.stations,
                MODE_SALE if (auto_start and auto_mode == "sale") else MODE_WATCH,
                alias_rules=self.station_alias_rules,
            )
        except ValueError as exc:
            raise ValueError("当前行程条件无效，无法保存方案：%s" % exc) from exc
        try:
            presale_days = int(snapshot.get("presale_days", self.sale_cfg.get("presale_days", 15)) or 15)
        except (TypeError, ValueError):
            presale_days = 15
        record = make_scenario(
            name, snapshot,
            sale_date=sale_date, sale_time=sale_time, presale_days=presale_days,
            auto_start=auto_start, lead_minutes=lead_minutes, auto_mode=auto_mode,
        )
        self.scenarios[record["name"]] = record
        save_scenarios(self.scenarios)
        self._schedule_logged.clear()
        self.log(
            "已保存场景方案「%s」：开售 %s；%s"
            % (
                record["name"],
                record.get("sale_date") or "按预售期推算",
                ("预约提前 %d 分钟自动开始" % record["lead_minutes"]) if record.get("auto_start") else "未启用预约",
            )
        )
        return record

    def delete_scenario(self, name: str) -> bool:
        if name not in self.scenarios:
            return False
        self.scenarios.pop(name, None)
        save_scenarios(self.scenarios)
        self.log("已删除场景方案「%s」" % name)
        return True

    def load_scenario(self, name: str, *, notify: bool = True) -> bool:
        record = self.scenarios.get(name)
        if record is None:
            return False
        if notify and self._is_busy():
            messagebox.showinfo("载入方案", "当前有任务或查询在进行，请稍候再载入方案。", parent=self)
            return False
        missing = self._apply_scenario_record(record)
        if notify:
            self.log("已载入场景方案「%s」到主界面" % name)
            if missing:
                message = (
                    "方案「%s」已载入，但以下乘车人尚未出现在当前联系人列表：%s。"
                    "请先检查登录并读取联系人后再开始。" % (name, "、".join(missing))
                )
                self.log("方案「%s」缺少联系人：%s" % (name, "、".join(missing)))
                self.state_var.set("已载入方案「%s」；部分乘车人尚未加载，请检查登录" % name)
                messagebox.showwarning("部分乘车人尚未加载", message, parent=self)
            else:
                self.state_var.set("已载入方案「%s」，可点击开始或等待预约自动启动" % name)
        return True

    def _schedule_tick(self):
        if self.__dict__.get("_shutdown_done"):
            return
        try:
            self._run_scheduled_scenarios()
        except Exception:
            try:
                self._log.exception("预约调度异常（已恢复调度）")
            except Exception:
                pass
        finally:
            if not self.__dict__.get("_shutdown_done"):
                try:
                    self._schedule_tick_id = self.after(1000, self._schedule_tick)
                except tk.TclError:
                    self._schedule_tick_id = None

    def _schedule_log_once(self, key: str, message: str) -> None:
        logged = self.__dict__.get("_schedule_logged")
        if logged is None:
            logged = set()
            self._schedule_logged = logged
        if key in logged:
            return
        logged.add(key)
        self.log(message)

    def _run_scheduled_scenarios(self, now: float | None = None) -> str | None:
        """检查已启用的预约方案；到开售前 N 分钟自动载入并在就绪后开始开售抢票。"""
        now = time.time() if now is None else float(now)
        for name, record in list(self.scenarios.items()):
            if not record.get("auto_start"):
                continue
            try:
                sale_dt = scenario_sale_datetime(record)
                sale_key = scenario_sale_key(record)
                sale_epoch = sale_dt.timestamp()
            except Exception as exc:
                self._schedule_log_once(
                    "invalid:%s:%s" % (name, exc),
                    "预约方案「%s」无法计算开售时间：%s；请打开方案库修正。" % (name, exc),
                )
                continue
            if record.get("last_triggered_sale_at") == sale_key:
                continue
            try:
                lead_minutes = max(1, min(60, int(record.get("lead_minutes", 3) or 3)))
            except (TypeError, ValueError):
                lead_minutes = 3
            trigger_epoch = sale_epoch - lead_minutes * 60
            if now < trigger_epoch:
                continue
            if now > sale_epoch + 180:
                record["last_triggered_sale_at"] = sale_key
                save_scenarios(self.scenarios)
                self._schedule_log_once(
                    "missed:%s:%s" % (name, sale_key),
                    "预约方案「%s」已错过 %s 的开售时间，未自动启动（程序当时未运行或未就绪）。" % (name, sale_key),
                )
                continue
            if self._is_busy() or (self._competition is not None and self._competition.is_alive()):
                continue
            trigger_id = "%s|%s" % (name, sale_key)
            if self.__dict__.get("_scenario_loaded_for") != trigger_id:
                if not self.load_scenario(name, notify=False):
                    continue
                self._scenario_loaded_for = trigger_id
                self.log(
                    "预约待命：方案「%s」已自动载入（开售 %s，提前 %d 分钟准备）"
                    % (name, sale_key, lead_minutes)
                )
            chosen = self._chosen_accounts()
            if not chosen:
                self.state_var.set("预约待命：方案「%s」没有勾选可用账号，等待处理…" % name)
                continue
            ready = all(
                self.account_status.get(account) == "有效"
                and self.account_contacts.get(account) is not None
                for account, _cookie in chosen
            )
            if not ready:
                self.state_var.set("预约待命：方案「%s」等待登录/联系人检查完成…" % name)
                if not self._checking_login:
                    self.check_login()
                continue
            # 公共版没有开售只读观测模式：只读预约走常规监控 MODE_WATCH（不下单）。
            mode = MODE_WATCH if record.get("auto_mode") == "observe" else MODE_SALE
            mode_label = "只读监控" if mode == MODE_WATCH else "开售抢票"
            self.log(
                "预约启动：方案「%s」开售 %s，提前 %d 分钟自动开始%s"
                % (name, sale_key, lead_minutes, mode_label)
            )
            self.start(mode)
            if self._running and self._competition is not None:
                record["last_triggered_sale_at"] = sale_key
                save_scenarios(self.scenarios)
                self._scenario_loaded_for = ""
                self.log("预约启动完成：方案「%s」已进入运行状态" % name)
                return name
        return None

    # ---------------- 系统托盘 ----------------

    def _ensure_tray(self):
        """确保系统托盘图标已创建；不可用时返回 None（不弹窗、不抛异常）。"""
        tray = self.__dict__.get("_tray")
        if tray is None:
            try:
                tray = SystemTray(
                    on_show=lambda: self.events.put(("tray_action", "show")),
                    on_exit=lambda: self.events.put(("tray_action", "exit")),
                    title=APP_TITLE,
                    name="ticket12306_public",
                )
            except Exception:
                return None
            if not tray.start():
                self.log("系统托盘不可用（pystray/Pillow 未安装或初始化失败）；关闭窗口将直接退出")
                return None
            self._tray = tray
        return tray

    def _hide_to_tray(self) -> bool:
        tray = self._ensure_tray()
        if tray is None:
            return False
        try:
            self.withdraw()
        except tk.TclError:
            return False
        if not self.__dict__.get("_tray_hint_shown", False):
            self._tray_hint_shown = True
            self.log(
                "窗口已隐藏到系统托盘，程序继续运行与计时（预约启动仍有效）；"
                "双击托盘图标重新打开，右键可退出程序。"
            )
            try:
                tray.notify(APP_TITLE, "已最小化到托盘，程序继续运行；预约启动仍会生效。")
            except Exception:
                pass
        return True

    def _on_tray_action(self, action) -> None:
        if action == "show":
            try:
                self.deiconify()
                self.lift()
                self.focus_force()
            except tk.TclError:
                pass
            return
        if action == "exit":
            self._tray_exit_requested = True
            try:
                self.deiconify()
                self.lift()
            except tk.TclError:
                pass
            self._on_close()

    # ---------------- 本轮战报的下一步动作 ----------------

    def continue_watch(self, minutes: int = 10) -> bool:
        """战报「继续蹲守」：转入定时常规监控（只提醒，不下单），到点自动停止。"""
        if self._is_busy():
            messagebox.showinfo("继续蹲守", "当前仍有任务或查询在进行，请稍候再试。", parent=self)
            return False
        self.log("继续蹲守：转入 %d 分钟常规监控（只提醒，不下单）" % int(minutes))
        self.start(MODE_WATCH)
        if not self._running or self._competition is None:
            return False
        competition = self._competition
        try:
            self.after(
                max(1, int(minutes)) * 60 * 1000,
                lambda: self._auto_stop_watch(competition, int(minutes)),
            )
        except tk.TclError:
            pass
        self.state_var.set(
            "继续蹲守：已转入 %d 分钟常规监控（只提醒，不下单；可随时点停止）" % int(minutes)
        )
        return True

    def _auto_stop_watch(self, competition, minutes: int) -> None:
        if self.__dict__.get("_competition") is competition and self._running and self._run_mode == MODE_WATCH:
            self.stop()
            self.state_var.set("继续蹲守已满 %d 分钟，已自动停止；可重新开始或放宽后重查" % int(minutes))
            self.log("继续蹲守计时结束，已自动停止常规监控")

    def _apply_relaxations(self, suggestions) -> list[str]:
        keys = {str(item.get("key")) for item in (suggestions or ())}
        changed = []
        if "clear_trains" in keys and hasattr(self, "trains_var"):
            if self.trains_var.get().strip():
                self.trains_var.set("")
                changed.append("取消优先车次限制")
        if "clear_time_windows" in keys and hasattr(self, "time_mode_var"):
            self.time_mode_var.set("range")
            for variable, value in (
                (self.depart_from_var, "00:00"), (self.depart_to_var, "23:59"),
                (self.arrive_from_var, "00:00"), (self.arrive_to_var, "23:59"),
            ):
                variable.set(value)
            self.depart_enabled_var.set(False)
            self.arrive_enabled_var.set(False)
            try:
                self._on_time_mode_change()
            except Exception:
                pass
            changed.append("时间窗改为全天")
        if "add_seats" in keys:
            seats = self.__dict__.get("selected_seats")
            if seats is None:
                seats = []
                self.selected_seats = seats
            added = []
            for seat in SEAT_CHOICES:
                if seat not in seats:
                    seats.append(seat)
                    added.append(seat)
            if added:
                if "people" in getattr(self, "_built_pages", set()):
                    self._render_seat_list()
                changed.append("补充席别：" + "、".join(added))
        return changed

    def relax_and_requery(self, target=None, report=None) -> bool:
        """战报「放宽条件重查」：一键放宽席别/时间窗/优先车次后重新只读查询。"""
        if self._is_busy():
            messagebox.showinfo("放宽条件重查", "当前仍有任务或查询在进行，请稍候再试。", parent=self)
            return False
        if target is None:
            try:
                target, _ = self._collect(MODE_WATCH)
            except Exception as exc:
                messagebox.showwarning("放宽条件重查", "当前行程条件无法读取：%s" % redact_text(str(exc)), parent=self)
                return False
        suggestions = suggest_relaxations(target, report)
        if not suggestions:
            messagebox.showinfo(
                "放宽条件重查",
                "当前条件已经是最宽松（席别已全选、时间窗全天、没有优先车次限制），没有可自动放宽的项；"
                "可以手动调整出发/到达站或日期后再查询。",
                parent=self,
            )
            return False
        lines = "\n".join("• " + item["label"] for item in suggestions)
        if not messagebox.askyesno(
            "放宽条件重查",
            "将对当前界面应用以下放宽：\n\n%s\n\n应用后立即重新查询可选票（只查询，不会下单）。是否继续？" % lines,
            parent=self,
        ):
            return False
        changed = self._apply_relaxations(suggestions)
        self.log("放宽条件重查：已应用 %d 项放宽（%s）" % (len(changed), "；".join(changed) or "无变化"))
        self.preview_tickets()
        return True

    # ---------------- 可选票预览 ----------------

    def preview_tickets(self):
        if self._is_busy():
            self.log("当前有任务或登录检查在进行，请稍候")
            return
        try:
            target, _ = self._collect(MODE_WATCH)
        except ValueError as exc:
            messagebox.showwarning("选票条件需调整", str(exc), parent=self)
            return
        chosen = self._chosen_accounts()
        if not chosen:
            messagebox.showwarning(
                "还没有可用账号",
                "请先点右上角「扫码登录」，登录并勾选要参与的账号后再查询余票。",
                parent=self,
            )
            return
        self._save_preferences()
        if self._task_registry.active_count("preview") > 0:
            self.log("上一次可选票查询仍在后台收尾，本次暂不发起新查询（避免线程堆积）")
            self.state_var.set("上一次可选票查询仍在后台收尾，请稍候再试")
            return
        self._previewing = True
        self._preview_generation = int(getattr(self, "_preview_generation", 0) or 0) + 1
        generation = self._preview_generation
        task = self._task_registry.start("preview", generation, label="查询可选票")
        if task is None:
            self._previewing = False
            self.log("可选票查询并发已达上限，本次未发起")
            self.state_var.set("上一次可选票查询仍在后台收尾，请稍候再试")
            return
        self._preview_task = task
        self._preview_cancel = task.cancel_event
        cancel_event = task.cancel_event
        budget_ms = route_budget_ms(len(target.route_options()))
        self._preview_budget_seconds = round(budget_ms / 1000.0, 1)
        self._update_controls()
        self.state_var.set("正在按当前选票条件查询可选票 ...")
        account, cookie = chosen[0]
        self.log("使用账号 %s 按主界面当前行程查询可选票（只查询，不会下单）" % account)
        threading.Thread(
            target=self._preview_worker,
            args=(account, cookie, target, self.time_mode_var.get(), generation, cancel_event, task),
            name="ticket-preview", daemon=True,
        ).start()
        self._arm_watchdog("_preview_watchdog", budget_ms, self._preview_timeout)

    def _preview_timeout(self):
        self._preview_watchdog = None
        if not getattr(self, "_previewing", False):
            return
        # 网络请求可能卡在系统层；解除界面等待，旧线程返回后按 generation 丢弃。
        cancel = getattr(self, "_preview_cancel", None)
        if cancel is not None:
            cancel.set()
        old_generation = getattr(self, "_preview_generation", 0)
        registry = self.__dict__.get("_task_registry")
        if registry is not None:
            registry.cancel("preview", old_generation)
        self._preview_task = None
        self._previewing = False
        self._preview_generation = int(getattr(self, "_preview_generation", 0) or 0) + 1
        self._update_controls()
        seconds = getattr(self, "_preview_budget_seconds", 30.0)
        self.state_var.set(
            "查询可选票超时（%g 秒），已解除界面锁定；后台旧查询正在收尾，完成前暂不能重试" % seconds
        )
        self.log(
            "查询可选票超时（%g 秒），已解除界面锁定；已请求取消后台查询并关闭会话，旧结果将被忽略" % seconds
        )

    def _preview_worker(self, account, cookie, target, time_mode="exact",
                        generation=None, cancel_event=None, task=None):
        sess = None

        def cancelled():
            return cancel_event is not None and cancel_event.is_set()

        def progress(text):
            if task is not None:
                task.heartbeat(text)
            if generation is not None:
                self.events.put(("preview_progress", (generation, text)))

        try:
            progress("正在初始化 12306 查询会话 …")
            sess = RailSession(cookie, background_interval=3.0, transaction_interval=0.5)
            if task is not None:
                task.attach_session(sess)
            sess.bootstrap()
            if cancelled():
                return
            progress("正在获取余票查询路径 …")
            query_url = discover_query_path(sess)
            if cancelled():
                return
            route_options = target.route_options()
            collector = RouteTicketCollector(route_options)
            total_routes = len(route_options)
            while True:
                pending = collector.pending_routes()
                if not pending:
                    break
                route = pending[0]
                if cancelled():
                    return
                progress("正在查询站对 %d/%d：%s …" % (
                    min(total_routes, len(collector.queried_routes) + 1),
                    total_routes, route.label,
                ))
                tickets, _ = query(
                    sess, target.train_date, route.from_code, route.to_code, query_url
                )
                collector.add(route, tickets)
                if cancelled():
                    return
            progress("正在整理候选结果 …")
            allowed_tickets = collector.tickets()
            found, waitlist_found, report = candidate_and_waitlist_report(
                allowed_tickets, target.trains, target.seats,
                passenger_count=max(1, len(target.passengers)),
                exclude_trains=target.exclude_trains,
                train_types=target.train_types,
                depart_from=target.depart_from, depart_to=target.depart_to,
                arrive_from=target.arrive_from, arrive_to=target.arrive_to,
                sort_by=target.sort_by,
            )
            report["station_ignored"] = collector.ignored_count
            report["unique_rows"] = len(collector.seen_rows)
            report["route_labels"] = [option.label for option in route_options]
            report["route_requests"] = len(collector.queried_routes)
            report["route_skips"] = len(collector.skipped_routes())
            report["duplicate_rows"] = collector.duplicate_rows
            report["time_mode"] = time_mode
            allowed_routes = collector.allowed_routes

            def decorate(matches):
                decorated = []
                for ticket, seat in matches:
                    actual_codes = (
                        str(ticket.get("from_code") or "").strip().upper(),
                        str(ticket.get("to_code") or "").strip().upper(),
                    )
                    actual_route = allowed_routes[actual_codes]
                    item = dict(ticket)
                    item["_route_label"] = actual_route.label
                    item["_route_changed"] = (
                        actual_route.from_code != target.from_code
                        or actual_route.to_code != target.to_code
                    )
                    decorated.append((item, seat))
                return decorated

            candidates = decorate(found)
            waitlist_items = decorate(waitlist_found)
            self.events.put(("preview_done", (candidates, None, target, report, waitlist_items, generation)))
        except AuthExpired as exc:
            self.events.put((
                "preview_done", (None, "登录态失效：" + redact_text(exc), target, None, [], generation),
            ))
        except Exception as exc:
            self.events.put((
                "preview_done", (None, "查询失败：" + redact_text(exc), target, None, [], generation),
            ))
        finally:
            if sess is not None:
                try:
                    sess.close()
                except Exception:
                    pass
            if task is not None:
                task.finish()

    @staticmethod
    def _preview_empty_detail(target, report):
        report = report or {}
        lines = []
        routes = report.get("route_labels") or [option.label for option in target.route_options()]
        lines.append("允许的到发站组合：" + "、".join(routes))
        total = int(report.get("total", 0) or 0)
        unique_rows = int(report.get("unique_rows", total) or 0)
        ignored = int(report.get("station_ignored", 0) or 0)
        lines.append("12306 返回去重车次 %d 趟，其中 %d 趟属于允许站点。" % (unique_rows, total))
        if ignored:
            lines.append("另有 %d 趟不在站点白名单内（例如邵阳北等），已排除。" % ignored)
        removed = report.get("removed") or {}
        examples = report.get("examples") or {}
        reasons = []
        if removed.get("not_whitelisted"):
            reasons.append("“优先车次”白名单排除了 %d 趟。" % removed["not_whitelisted"])
        if removed.get("excluded_trains"):
            reasons.append("“排除车次”排除了 %d 趟。" % removed["excluded_trains"])
        if removed.get("train_type"):
            ex = examples.get("train_type") or []
            ex_text = "、".join(
                "%s（%s）" % (
                    item.get("train_code", ""),
                    TRAIN_TYPE_LABELS.get(item.get("train_type"), item.get("train_type", "")),
                )
                for item in ex
            )
            allowed_types = report.get("allowed_types") or []
            missing_types = [
                TRAIN_TYPE_LABELS[code] for code in TRAIN_TYPE_CODES
                if code not in allowed_types
            ]
            detail = "“首选类型”排除了 %d 趟" % removed["train_type"]
            if ex_text:
                detail += "，例如 %s" % ex_text
            if missing_types:
                detail += "；当前未勾选：%s" % "、".join(missing_types)
            reasons.append(detail + "。")
        if removed.get("not_bookable"):
            reasons.append("12306 标记为暂不可订的有 %d 趟。" % removed["not_bookable"])
        if removed.get("missing_secret"):
            reasons.append("缺少下单凭证的有 %d 趟。" % removed["missing_secret"])
        windows = report.get("time_windows") or {}
        if removed.get("depart_time"):
            ex = examples.get("depart_time") or []
            ex_text = "、".join(
                "%s %s" % (item.get("train_code", ""), item.get("start_time", ""))
                for item in ex
            )
            detail = "出发时间窗 %s–%s 排除了 %d 趟" % (
                windows.get("depart_from", target.depart_from),
                windows.get("depart_to", target.depart_to),
                removed["depart_time"],
            )
            if ex_text:
                detail += "，例如 %s" % ex_text
            reasons.append(detail + "。")
        if removed.get("arrive_time"):
            ex = examples.get("arrive_time") or []
            ex_text = "、".join(
                "%s %s" % (item.get("train_code", ""), item.get("arrive_time", ""))
                for item in ex
            )
            detail = "到达时间窗 %s–%s 排除了 %d 趟" % (
                windows.get("arrive_from", target.arrive_from),
                windows.get("arrive_to", target.arrive_to),
                removed["arrive_time"],
            )
            if ex_text:
                detail += "，例如 %s" % ex_text
            reasons.append(detail + "。")
        if removed.get("seat_or_inventory"):
            seats = "、".join(report.get("seat_order") or list(target.seats))
            ex = examples.get("seat_or_inventory") or []
            ex_text = "、".join(
                "%s（%s）" % (
                    item.get("train_code", ""),
                    "，".join(
                        "%s余票%s" % (seat, count)
                        for seat, count in (item.get("available") or {}).items()
                    ),
                )
                for item in ex[:2]
            )
            detail = "席别/余票排除了 %d 趟（只查 %s，需满足 %d 位乘车人）" % (
                removed["seat_or_inventory"], seats, report.get("required_passengers", 1),
            )
            if ex_text:
                detail += "，例如 %s" % ex_text
            reasons.append(detail + "。")
        if reasons:
            lines.append("")
            lines.append("主要是被以下条件筛掉：")
            lines.extend("• " + reason for reason in reasons[:7])
        waitlist_info = report.get("waitlist") or {}
        waitlist_count = int(waitlist_info.get("candidates", 0) or 0)
        lines.append("")
        if waitlist_count > 0:
            examples = report.get("waitlist_examples") or []
            example_text = "、".join(
                "%s %s %s" % (
                    item.get("train_code", ""), item.get("start_time", ""), item.get("seat", ""),
                )
                for item in examples[:5]
            )
            lines.append("官方候补提示（仅供引导，本程序不会自动提交候补）：")
            lines.append(
                "• 本次识别到 %d 个可候补的“车次+席别”组合%s。" % (
                    waitlist_count, ("，例如 " + example_text) if example_text else "",
                )
            )
            lines.append(
                "• 请打开 12306 官方 App 或网站，手动选择并提交候补；可候补组合、预付款、"
                "截止兑现时间等均以 12306 页面为准。"
            )
            lines.append(
                "• 候补排队期间建议停止同行程的自动占座，避免候补兑现与普通购票产生重复订单。"
            )
        else:
            lines.append(
                "官方候补提示：本次接口返回中没有识别到符合当前筛选条件的候补组合；"
                "如果 12306 官方页面显示可候补，请直接在官方 App 或网站手动办理。"
                "本程序只做识别与提醒，不会自动提交候补。"
            )
        if report.get("time_mode") == "exact":
            lines.append("")
            lines.append(
                "提示：当前是「具体时刻（目标±容差）」模式。界面的两个时刻分别是"
                "“目标出发时刻”和“目标到达时刻”，不是出发时段的起止边界。"
                "要按某段出发时间找票，请点「时间段范围」；到达不限制就选「全天」。"
            )
        if (
            report.get("time_mode") == "range"
            and windows.get("depart_to") not in (None, "23:59")
            and removed.get("depart_time")
        ):
            lines.append(
                "提示：出发时间上限当前为 %s，并未覆盖到 23:59；全天请直接选「全天」预设。"
                % windows.get("depart_to")
            )
        if (
            report.get("time_mode") == "range"
            and windows.get("arrive_to") not in (None, "23:59")
            and removed.get("arrive_time")
        ):
            lines.append(
                "提示：到达时间上限当前为 %s，并未覆盖到 23:59；全天请直接选「全天」预设。"
                % windows.get("arrive_to")
            )
        presale = report.get("presale") or []
        if presale:
            lines.append("")
            lines.append("另有 %d 趟已排班、尚未到起售时间的车次（不是无票）：" % len(presale))
            for item in presale[:12]:
                lines.append(
                    "  %s %s→%s：%s 起售（%s）"
                    % (
                        item.get("train_code", ""), item.get("start_time", ""),
                        item.get("arrive_time", ""),
                        item.get("sale_time") or "以12306为准",
                        "、".join(item.get("seats") or ()),
                    )
                )
        lines.append("")
        lines.append("这是当前全部筛选条件叠加后的结果，不代表 12306 上全天没有票。修改条件后请重新查询。")
        return "\n".join(lines)

    def _on_preview_progress(self, payload):
        generation, text = payload
        if generation != getattr(self, "_preview_generation", None) or not self._previewing:
            return
        self.state_var.set(str(text))
        task = self.__dict__.get("_preview_task")
        if task is not None and getattr(task, "generation", None) == generation:
            task.heartbeat(str(text))
            # 每收到一次阶段进度就续期：只要查询还在推进，就不会被固定 30 秒误杀；
            # 真正卡住时（连续 30 秒无任何进度）才由 watchdog 解锁并取消后台会话。
            self._preview_budget_seconds = round(HEARTBEAT_GRACE_MS / 1000.0, 1)
            self._arm_watchdog("_preview_watchdog", HEARTBEAT_GRACE_MS, self._preview_timeout)

    def _on_preview_done(self, payload):
        candidates, error, target, report, waitlist_items = payload[:5]
        generation = payload[5] if len(payload) > 5 else None
        if generation is not None and generation != getattr(self, "_preview_generation", generation):
            return
        try:
            if getattr(self, "_preview_watchdog", None) is not None:
                self.after_cancel(self._preview_watchdog)
        except tk.TclError:
            pass
        self._preview_watchdog = None
        self._preview_task = None
        waitlist_items = list(waitlist_items or [])
        self._previewing = False
        self._update_controls()
        if self._close_when_done:
            self._shutdown()
            return
        if error:
            self.state_var.set("可选票查询失败，请查看日志")
            self.log(error)
            messagebox.showerror("查询失败", error, parent=self)
            return
        if not candidates:
            presale_items = list((report or {}).get("presale") or [])
            presale_count = len(presale_items)
            if waitlist_items:
                self.state_var.set(
                    "当前无可直接购买车票；发现 %d 个官方候补候选%s，请选择可预选项"
                    % (len(waitlist_items), ("、%d 趟未起售" % presale_count) if presale_count else "")
                )
            elif presale_count:
                self.state_var.set(
                    "当前无可直接购买车票；发现 %d 趟尚未起售，请在候选窗口选择并应用" % presale_count
                )
            else:
                self.state_var.set("当前筛选条件下没有匹配车次，请查看筛选诊断")
            detail = self._preview_empty_detail(target, report)
            if waitlist_items or presale_items:
                self.log(
                    "可选票查询无直接可购车次，转为统一候选选择：候补 %d 个，未起售 %d 趟；%s"
                    % (len(waitlist_items), presale_count, detail.replace("\n", " | "))
                )
                if self._preview_dialog is not None:
                    self._preview_dialog.destroy()
                self._preview_dialog = PreviewDialog(
                    self, [], target, waitlist_items=waitlist_items,
                    presale_items=presale_items,
                )
                return
            self.log("可选票查询没有匹配车次：" + detail.replace("\n", " | "))
            messagebox.showinfo(
                "当前筛选条件下没有匹配车次",
                detail,
                parent=self,
            )
            return
        state_text = "找到 %d 个可购组合，请选择你需要的票" % len(candidates)
        if waitlist_items:
            state_text += "；另有 %d 个候补候选（需在 12306 手动提交）" % len(waitlist_items)
        self.state_var.set(state_text)
        if self._preview_dialog is not None:
            self._preview_dialog.destroy()
        self._preview_dialog = PreviewDialog(
            self, candidates, target, waitlist_items=waitlist_items,
            presale_items=(report or {}).get("presale") or [],
        )

    def apply_candidate(self, ticket: dict, seat: str):
        self.apply_candidates([(ticket, seat, "可购", "")])

    def apply_candidates(self, items):
        """应用一个或多个候选组合（可购/候补/未起售）到当前行程预选。"""
        selected = []
        for item in items or ():
            try:
                ticket, seat = item[0], item[1]
                kind = item[2] if len(item) > 2 else "可购"
                sale_time = item[3] if len(item) > 3 else ""
            except Exception:
                continue
            code = str((ticket or {}).get("train_code") or "").upper()
            if not code or not seat:
                continue
            selected.append((ticket, str(seat), str(kind or ""), str(sale_time or "")))
        if not selected:
            return
        codes = list(dict.fromkeys(code for code, _seat, _kind, _t in [
            (str(t.get("train_code") or "").upper(), s, k, st) for t, s, k, st in selected
        ] if code))
        self.trains_var.set(",".join(codes))
        excluded = [
            item for item in _split_train_codes(self.exclude_var.get())
            if item.upper() not in set(codes)
        ]
        self.exclude_var.set(",".join(excluded))
        seats = []
        for _ticket, seat, _kind, _sale in selected:
            if seat in SEAT_CHOICES and seat not in seats:
                seats.append(seat)
        if seats:
            self.selected_seats = seats + [s for s in self.selected_seats if s not in seats]
        for code in codes:
            type_code = train_type_key(code)
            if type_code in self.train_type_vars:
                self.train_type_vars[type_code].set(True)
        presale_times = [st for _t, _s, kind, st in selected if kind == "未起售" and st]
        if presale_times:
            sale_time = min(presale_times)
            self.sale_cfg["sale_date"] = self.date_var.get().strip()
            self.sale_cfg["sale_time"] = sale_time
        self._render_seat_list()
        self._save_preferences()
        routes = []
        for ticket, _seat, _kind, _sale in selected:
            label = str(ticket.get("_route_label") or "").strip()
            if label and label not in routes:
                routes.append(label)
        route_note = (" · " + "、".join(routes)) if routes else ""
        summary = "、".join("%s %s" % (
            str(t.get("train_code") or "").upper(), s
        ) for t, s, _k, _st in selected)
        tail = ""
        if presale_times:
            tail = "；未起售车次开售目标已设为 %s %s" % (
                self.sale_cfg["sale_date"], min(presale_times),
            )
        state = "已应用 %d 个预选组合：%s%s%s" % (
            len(selected), summary, route_note, tail,
        )
        self.state_var.set(state)
        self.log(state + "；点「开始抢票」后优先按这些车次和席别匹配")
        bound = [name for name, _ in self._chosen_accounts() if name in self.account_targets]
        if bound:
            self.log(
                "提示：账号 %s 使用各自绑定的行程，本次应用只更新主界面与未绑定账号；"
                "需更新绑定账号时请先「载入」其行程，修改后再点「重新绑定当前」"
                % "、".join(bound)
            )

    # ---------------- 启动与停止任务 ----------------

    def _contact_problem_for_job(self, job):
        """只检查一个账号；返回 None 表示该账号可自动下单。"""
        if job.mode == MODE_WATCH:
            return None
        name = job.account_name
        status = self.account_status.get(name, "未检查")
        contacts = self.account_contacts.get(name)
        if status != "有效" or contacts is None:
            return "账号「%s」尚未通过登录/联系人检查（当前状态：%s）" % (name, status)
        missing = [p for p in job.target.passengers if p not in contacts]
        if missing:
            return "账号「%s」的联系人中没有所选乘车人：%s" % (name, "、".join(missing))
        return None

    def _contact_problems_for_jobs(self, jobs):
        """兼容性查询接口：返回所有不适合自动下单的账号说明。"""
        problems = []
        for job in jobs:
            problem = self._contact_problem_for_job(job)
            if problem:
                problems.append(problem)
        return problems

    def _partition_jobs_for_start(self, jobs):
        """按账号隔离启动校验：返回 (可运行任务, [(账号名, 跳过原因)])。"""
        runnable = []
        skipped = []
        for job in jobs:
            problem = self._contact_problem_for_job(job)
            if problem:
                skipped.append((job.account_name, problem))
            else:
                runnable.append(job)
        return runnable, skipped

    def start(self, mode: str):
        if self._is_busy():
            self.log("当前有任务、预览或登录检查在进行，请稍候")
            return
        if self._competition is not None and self._competition.is_alive():
            self.log("已有任务在运行，请先停止")
            return
        chosen = self._chosen_accounts()
        if not chosen:
            messagebox.showwarning(
                "还没有勾选账号",
                "请到左侧「账号与登录」勾选你想使用的账号；账号失效时可先扫码重登或点「检查登录」。",
                parent=self,
            )
            return
        base_snapshot = self._preference_snapshot()
        try:
            interval = float(self.interval_var.get())
        except (TypeError, ValueError):
            messagebox.showwarning("选票条件需调整", "轮询间隔必须为数字", parent=self)
            return
        if not (3.0 <= interval <= 3600.0):
            messagebox.showwarning("选票条件需调整", "轮询间隔应在 3 到 3600 秒之间", parent=self)
            return
        success_policy = SUCCESS_POLICY_CODES.get(
            self.success_policy_var.get(), SUCCESS_STOP_GROUP
        )
        try:
            max_orders = int(self.max_orders_var.get())
            if not (0 <= max_orders <= 999):
                raise ValueError
        except (TypeError, ValueError):
            messagebox.showwarning("成功策略需调整", "订单上限应为 0 到 999 的整数（0 表示不限）", parent=self)
            return
        jobs = []
        skipped_problems = []
        skipped_names = []
        for name, cookie in chosen:
            try:
                target = self._build_target_for_account(name, mode, base_snapshot)
            except ValueError as exc:
                skipped_names.append(name)
                skipped_problems.append(
                    "账号「%s」的行程设置需调整：%s" % (name, exc)
                )
                continue
            jobs.append(RunnerJob(name, cookie, target, mode))
        jobs, contact_skips = self._partition_jobs_for_start(jobs)
        for name, problem in contact_skips:
            skipped_names.append(name)
            skipped_problems.append(problem)
        if not jobs:
            detail = "\n".join("• " + item for item in skipped_problems)
            messagebox.showwarning(
                "没有可运行的账号",
                detail + "\n\n本次没有启动任何账号。请只勾选你想用的账号，"
                "到右上角重新扫码或点「检查登录」；若提示联系人缺失，请改勾该账号实际有的乘车人。",
                parent=self,
            )
            self.state_var.set("未开始：所选账号均不可用；其他未选账号不受影响")
            self.log("未开始：所选账号均不可运行：" + "；".join(skipped_problems))
            return
        for item in skipped_problems:
            self.log("已单独跳过不可用账号（不影响其他账号继续运行）：" + item)
        skipped_note = (
            "；已跳过账号：" + "、".join(dict.fromkeys(skipped_names))
            if skipped_names else ""
        )
        if not self._confirm_startup_conflicts(jobs):
            self.state_var.set("未启动：检测到同行人购票冲突，已取消；请调整后再启动")
            self.log("用户因同行人购票冲突取消启动")
            return
        self._save_preferences()
        policy_overrides = {}
        if mode == MODE_SALE:
            policy_overrides = {
                "sale_interval": float(self.sale_cfg["sale_interval"]),
                "sale_lead_seconds": float(self.sale_cfg["sale_lead_seconds"]),
                "sale_window_seconds": float(self.sale_cfg["sale_window_seconds"]),
            }
        policy = replace(
            RuntimePolicy(), poll_interval=interval,
            success_policy=success_policy, max_orders=max_orders, **policy_overrides,
        )
        self._outcomes = []
        self._announced_order_runs = set()
        self._linked_stop_reasons = {}
        self._remaining = len(jobs)
        self._stop_requested = False
        self._run_mode = mode
        self._close_when_done = False
        self._competition = TaskCoordinator(
            jobs, policy, self.notifier, self.journal,
            success_policy=success_policy, max_orders=max_orders,
            on_result=lambda job, outcome: self.events.put(("job_result", (job, outcome))),
            on_status=lambda job, state, detail: self.events.put(
                ("task_status", (job.job_id, state, detail))
            ),
        )
        self._reset_task_rows(jobs)
        self._set_running(True)
        label = "监控" if mode == MODE_WATCH else ("开售抢票" if mode == MODE_SALE else "抢票")
        unique_targets = list(dict.fromkeys(job.target for job in jobs))
        if len(unique_targets) == 1:
            only = unique_targets[0]
            self.state_var.set(
                "%s运行中：%s → %s%s" % (
                    label, only.from_station, only.to_station, skipped_note,
                )
            )
        else:
            self.state_var.set(
                "%s运行中：%d 个账号，%d 个独立行程（按行程分别停止）%s"
                % (label, len(jobs), len(unique_targets), skipped_note)
            )
        self.log(
            "开始%s：%d 个账号，%d 个独立行程；成功策略=%s；订单上限=%s"
            % (
                label, len(jobs), len(unique_targets),
                SUCCESS_POLICY_LABELS[success_policy],
                "不限" if max_orders == 0 else "%d单" % max_orders,
            )
        )
        for job in jobs:
            target = job.target
            self.log(
                "账号「%s」→ %s→%s %s；优先车次=%s；排除=%s；席别=%s；时间=%s-%s；乘车人=%d位"
                % (
                    job.account_name, target.from_station, target.to_station, target.train_date,
                    ",".join(target.trains) or "按排序", ",".join(target.exclude_trains) or "无",
                    ",".join(target.seats), target.depart_from, target.depart_to,
                    len(target.passengers),
                ),
                account=job.account_name,
            )
        self._competition.start()
        self._show_page("tasks")
        if mode == MODE_SALE:
            self.after(200, self._tick_sale_status)

    def _reset_task_rows(self, jobs):
        if "tasks" not in getattr(self, "_built_pages", set()):
            self._ensure_page("tasks")
        for item in self.task_tree.get_children():
            self.task_tree.delete(item)
        self.task_rows = {}
        self.job_by_id = {}
        for job in jobs:
            target = job.target
            route = "%s→%s" % (target.from_station, target.to_station)
            trains = ",".join(target.trains) if target.trains else "自动选车"
            target_text = "%s / %s" % (trains, "/".join(target.seats))
            values = (
                job.account_name, route, target.train_date, target_text,
                "准备中", "等待启动", "",
            )
            iid = job.job_id
            self.task_tree.insert("", "end", iid=iid, values=values)
            self.task_rows[iid] = {
                "status": "准备中", "detail": "等待启动", "job": job,
            }
            self.job_by_id[iid] = job
        self._refresh_task_summary(final=False)

    def _refresh_task_summary(self, *, final: bool):
        if not hasattr(self, "task_rows"):
            return
        counts = {}
        for row in self.task_rows.values():
            state = row.get("status") or "未知"
            counts[state] = counts.get(state, 0) + 1
        terminal = {"已下单", "待核对", "登录失效", "达到上限", "异常", "已停止", "验证通过"}
        active = sum(
            1 for row in self.task_rows.values()
            if (row.get("status") or "未知") not in terminal
        )
        ordered = sum(1 for row in self.task_rows.values() if row.get("status") == "已下单")
        attention = sum(
            1 for row in self.task_rows.values()
            if row.get("status") in {"待核对", "登录失效", "达到上限", "异常"}
        )
        if hasattr(self, "metric_vars"):
            self.metric_vars["total"].set(str(len(self.task_rows)))
            self.metric_vars["active"].set(str(active))
            self.metric_vars["success"].set(str(ordered))
            self.metric_vars["attention"].set(str(attention))
        targets = len({job.target for job in self.job_by_id.values()})
        detail = "；".join("%s %d" % item for item in counts.items())
        prefix = "本次运行已结束" if final else "本次运行"
        self.task_summary_var.set(
            "%s：%d 个账号，%d 个行程%s"
            % (prefix, len(self.task_rows), targets, ("｜" + detail) if detail else "")
        )

    @staticmethod
    def _task_row_tag(state: str) -> str:
        if state in {"已下单", "验证通过"}:
            return "success"
        if state in {"待核对", "达到上限"}:
            return "warn"
        if state in {"登录失效", "异常"}:
            return "error"
        if state in {"已停止", "正在停止"}:
            return "muted"
        return ""

    def _on_task_status(self, payload):
        job_id, state, detail = payload
        row = self.task_rows.get(job_id)
        if row is None:
            return
        row["status"] = str(state)
        row["detail"] = str(detail or "")
        current = self.task_tree.item(job_id, "values")
        if current:
            values = list(current)
            while len(values) < 7:
                values.append("")
            values[4] = row["status"]
            values[5] = row["detail"][:180]
            values[6] = time.strftime("%H:%M:%S")
            tag = self._task_row_tag(row["status"])
            self.task_tree.item(job_id, values=values, tags=(tag,) if tag else ())
            self.task_tree.see(job_id)
        self._refresh_task_summary(final=False)

    def stop_selected_job(self):
        if not self._running or self._competition is None:
            return
        selection = self.task_tree.selection()
        if not selection:
            messagebox.showinfo("停止所选账号", "请先在「实时任务」表中选择一个账号。", parent=self)
            return
        job_id = selection[0]
        row = self.task_rows.get(job_id)
        if row is None:
            return
        terminal = {"已下单", "待核对", "登录失效", "达到上限", "异常", "已停止", "验证通过"}
        if row.get("status") in terminal:
            messagebox.showinfo("任务已结束", "该账号任务已经结束，无需再次停止。", parent=self)
            return
        if self._competition.stop_job(job_id):
            self._on_task_status((job_id, "正在停止", "已请求停止该账号"))
            job = self.job_by_id.get(job_id)
            if job is not None:
                self.log(
                    "已请求停止账号「%s」；已发出的确认占座请求仍会等待结果明确"
                    % job.account_name,
                    account=job.account_name,
                )

    def _confirm_startup_conflicts(self, jobs) -> bool:
        """启动前同行人冲突提示：同名+同日+时段可能重叠时由用户决定是否继续。"""
        conflicts = find_startup_conflicts(jobs)
        if not conflicts:
            return True

        def describe(item):
            target = item.target
            trains = ",".join(target.trains) if target.trains else "自动选车"
            seats = "/".join(target.seats)
            return "账号「%s」%s→%s %s（%s · %s）" % (
                item.account_name, target.from_station, target.to_station,
                target.train_date, trains, seats,
            )

        lines = []
        for item in conflicts[:8]:
            reason = (
                "同一车次 " + "、".join(item["shared_trains"])
                if item.get("shared_trains") else "出行时段可能重叠"
            )
            lines.append(
                "• 乘车人 %s（%s）：\n  %s\n  ↔ %s"
                % (
                    "、".join(item["passengers"]), reason,
                    describe(item["a"]), describe(item["b"]),
                )
            )
        if len(conflicts) > 8:
            lines.append("…另有 %d 对冲突未列出" % (len(conflicts) - 8))
        text = (
            "检测到同一乘车人同一天存在可能重叠的购票任务：\n\n"
            + "\n".join(lines)
            + "\n\n若继续启动：任一任务成功下单或进入待核对后，系统会自动停止与它冲突的其他任务；"
            "但两笔任务几乎同时命中时仍可能短暂并发。\n"
            "提醒：冲突按乘车人姓名 + 日期 + 时间窗判断，同名不同人可能被误报。\n\n"
            "建议取消启动，只保留其中一个；是否仍然继续启动？"
        )
        self.log("检测到同行人购票冲突可能：%d 对，等待用户确认是否继续" % len(conflicts))
        return bool(messagebox.askyesno("同行人购票冲突提醒", text, parent=self))

    def _stop_conflicting_jobs(self, job, outcome) -> list:
        """成功下单或待核对后，联动停止与同行人时间重叠的其他下单任务。"""
        competition = self.__dict__.get("_competition")
        if competition is None:
            return []
        rows = self.__dict__.get("task_rows") or {}
        jobs = [
            row.get("job") for row in rows.values()
            if isinstance(row, dict) and row.get("job") is not None
        ]
        if not jobs:
            return []
        reasons = self.__dict__.get("_linked_stop_reasons")
        if reasons is None:
            reasons = {}
            self._linked_stop_reasons = reasons
        terminal = {"已下单", "待核对", "登录失效", "达到上限", "异常", "已停止", "验证通过"}
        stopped = []
        for other in find_conflicting_jobs(jobs, job, outcome):
            if other.job_id == job.job_id:
                continue
            row = rows.get(other.job_id) or {}
            if row.get("status") in terminal:
                continue
            if outcome.kind == OUTCOME_ORDERED:
                detail = "同行人已由账号「%s」成功购票，本账号已联动停止" % job.account_name
            else:
                detail = "同行人订单在账号「%s」待核对，为避免重复本账号已联动停止" % job.account_name
            if competition.stop_job(other.job_id):
                stopped.append(other)
                reasons[other.job_id] = detail
                self._on_task_status((other.job_id, "正在停止", detail))
                self.log(
                    "同行人防重联动停止：账号「%s」——%s" % (other.account_name, detail)
                )
        return stopped

    def _announce_order_success(self, job, outcome, linked_stopped=()):
        key = outcome.run_id if outcome.run_id is not None else id(outcome)
        if key in self._announced_order_runs:
            return
        self._announced_order_runs.add(key)
        order_ids = ", ".join(outcome.order_ids) or "见 12306 订单页"
        tail = "；其他账号按当前成功策略处理" if self._remaining > 0 else ""
        if linked_stopped:
            names = "、".join("账号「%s」" % item.account_name for item in linked_stopped)
            linked_note = "；已联动停止冲突任务：" + names
            tail = (tail + linked_note) if tail else linked_note
        self.state_var.set(
            "账号「%s」已抢到票：订单号 %s（请在 30 分钟内支付）%s"
            % (job.account_name, order_ids, tail)
        )
        messagebox.showinfo(
            "抢票成功",
            "账号「%s」已抢到票，订单号：%s%s\n\n"
            "请在 30 分钟内到 12306 App/网页完成支付。\n不付款请尽快取消订单。"
            % (job.account_name, order_ids, tail),
            parent=self,
        )

    def _on_job_result(self, job, outcome):
        reasons = self.__dict__.get("_linked_stop_reasons") or {}
        linked_reason = reasons.get(job.job_id)
        if linked_reason and outcome.kind == OUTCOME_STOPPED:
            outcome = replace(outcome, message=linked_reason)
        stopped = []
        if outcome.kind in (OUTCOME_ORDERED, OUTCOME_UNCERTAIN):
            stopped = self._stop_conflicting_jobs(job, outcome)
        self._outcomes.append((job, outcome))
        self._remaining = max(0, self._remaining - 1)
        if outcome.kind == OUTCOME_AUTH:
            self.account_status[job.account_name] = "失效"
            self._render_accounts()
        if outcome.kind == OUTCOME_ORDERED:
            if stopped:
                self._announce_order_success(job, outcome, linked_stopped=stopped)
            else:
                self._announce_order_success(job, outcome)
        elif linked_reason and outcome.kind == OUTCOME_STOPPED:
            self._on_task_status((job.job_id, "已停止", linked_reason))
            self.log("账号「%s」已按同行人防重规则停止" % job.account_name)
        if self._remaining == 0:
            self._finish_run()

    def _tick_sale_status(self):
        if not self._running or self._run_mode != MODE_SALE or self._stop_requested:
            return
        try:
            sale_dt = parse_china_datetime(
                self.sale_cfg.get("sale_date", ""), self.sale_cfg.get("sale_time", "")
            )
            epoch = sale_dt.timestamp()
            remaining = epoch - time.time()
            lead = float(self.sale_cfg["sale_lead_seconds"])
            window = float(self.sale_cfg["sale_window_seconds"])
            if remaining > lead:
                text = "开售待命：距 %s 开售还有 %s（开售前 %g 秒开始查票）" % (
                    sale_dt.strftime("%m-%d %H:%M:%S"), _format_wait(remaining), lead,
                )
            elif remaining > 0:
                text = "开售前待命中：距 %s 开售还有 %s" % (
                    sale_dt.strftime("%H:%M:%S"), _format_wait(remaining),
                )
            elif remaining > -window:
                text = "开售冲刺中：已开售 %s，正在自动抢票" % _format_wait(-remaining)
            else:
                text = "开售冲刺已结束：正在常规监控继续捡漏"
            self.state_var.set(text)
        except (ValueError, TypeError, KeyError):
            pass
        self.after(1000, self._tick_sale_status)

    def _finish_run(self):
        stop_requested = self._stop_requested
        outcomes = [outcome for _, outcome in self._outcomes]
        ordered = [
            (job, outcome) for job, outcome in self._outcomes
            if outcome.kind == OUTCOME_ORDERED
        ]
        uncertain = [
            (job, outcome) for job, outcome in self._outcomes
            if outcome.kind == OUTCOME_UNCERTAIN
        ]
        validated = [outcome for outcome in outcomes if outcome.kind == OUTCOME_VALIDATED]
        errors = [outcome for outcome in outcomes if outcome.kind == OUTCOME_ERROR]
        self._competition = None
        self._run_mode = None
        self._set_running(False)
        self._refresh_task_summary(final=True)
        uncertain_details = "\n".join(
            "账号 %s，记录 #%s：%s" % (job.account_name, outcome.run_id, outcome.message)
            for job, outcome in uncertain
        )
        if ordered:
            lines = [
                "账号 %s：%s" % (job.account_name, ", ".join(outcome.order_ids))
                for job, outcome in ordered
            ]
            if uncertain:
                self.state_var.set(
                    "本轮结束：已锁定 %d 个订单（30 分钟内支付）；另有 %d 个订单待核对"
                    % (len(ordered), len(uncertain))
                )
            else:
                self.state_var.set(
                    "本轮结束：已锁定 %d 个订单（30 分钟内支付）" % len(ordered)
                )
            extra = ""
            if uncertain:
                extra = (
                    "\n\n另有账号订单结果待核对：\n%s\n请先到 12306 核对未完成订单；"
                    "确认后请点击主界面右上角「待核对」按钮处理。" % uncertain_details
                )
            unannounced = [
                (job, outcome) for job, outcome in ordered
                if (outcome.run_id if outcome.run_id is not None else id(outcome))
                not in self._announced_order_runs
            ]
            if unannounced:
                messagebox.showinfo(
                    "抢票成功",
                    "%s\n\n请在 30 分钟内到 12306 App/网页完成支付。\n不付款请尽快取消订单。"
                    % "\n".join(
                        "账号 %s：%s" % (job.account_name, ", ".join(outcome.order_ids))
                        for job, outcome in unannounced
                    ) + extra,
                    parent=self,
                )
            elif uncertain:
                self.open_order_review()
        elif uncertain:
            self.state_var.set("订单结果待核对，已停止自动重试")
            self.open_order_review()
        elif validated:
            self.state_var.set("链路验证通过（未锁定席位）")
            messagebox.showinfo("验证通过", "已走到确认占座前，本次没有锁定席位。", parent=self)
        elif stop_requested or (outcomes and all(o.kind == OUTCOME_STOPPED for o in outcomes)):
            self.state_var.set("已停止")
        elif errors:
            self.state_var.set("任务异常结束，请查看运行日志")
        elif any(o.kind == OUTCOME_EXHAUSTED for o in outcomes):
            self.state_var.set("已结束（达到轮询上限）")
        else:
            self.state_var.set("已结束")
        try:
            ResultCardDialog(self, self._outcomes, stop_requested=stop_requested)
        except Exception:
            pass
        if self._close_when_done:
            self._shutdown()

    def stop(self):
        if self._previewing and not self._running:
            cancel = getattr(self, "_preview_cancel", None)
            if cancel is not None:
                cancel.set()
            old_generation = getattr(self, "_preview_generation", 0)
            registry = self.__dict__.get("_task_registry")
            if registry is not None:
                registry.cancel("preview", old_generation)
            self._preview_task = None
            self._preview_generation = int(getattr(self, "_preview_generation", 0) or 0) + 1
            self._previewing = False
            self._update_controls()
            self.state_var.set("已取消可选票查询")
            self.log("已取消可选票查询；已请求关闭后台查询会话，旧结果将被忽略，收尾完成前暂不能重试")
            return
        if not self._running or self._competition is None:
            return
        self._stop_requested = True
        self._competition.stop()
        self._update_controls()
        self.state_var.set("正在停止所有账号任务；确认占座后的等待会继续到结果明确")
        self.log("已请求停止全部账号任务；确认占座后的等待会继续到订单结果明确")

    def _is_busy(self) -> bool:
        return self._running or self._checking_login or self._previewing

    def _set_running(self, running: bool):
        self._running = running
        if not running:
            self._stop_requested = False
        self._update_controls()

    def _update_controls(self):
        normal_or_disabled = "disabled" if self._is_busy() else "normal"
        for button in (
            getattr(self, "qr_btn", None), getattr(self, "login_btn", None),
            getattr(self, "manage_btn", None), getattr(self, "watch_btn", None),
            getattr(self, "buy_btn", None), getattr(self, "sale_btn", None),
            getattr(self, "preview_btn", None),
        ):
            if button is not None:
                button.configure(state=normal_or_disabled)
        stop_btn = getattr(self, "stop_btn", None)
        if stop_btn is not None:
            stop_btn.configure(
                state="normal" if (
                    (self._running and not self._stop_requested) or self._previewing
                ) else "disabled"
            )
        if hasattr(self, "stop_job_btn"):
            self.stop_job_btn.configure(state="normal" if self._running else "disabled")

    def _on_close(self):
        exiting = bool(self.__dict__.get("_tray_exit_requested", False)) or bool(
            self.__dict__.get("_force_exit", False)
        )
        if not exiting:
            # 用户点窗口关闭时不要默认驻留：每次询问「保留到托盘 / 退出程序 / 取消」。
            tray = self._ensure_tray()
            action = ask_close_action(self, tray_available=tray is not None)
            if action == "cancel":
                return
            if action == "tray":
                if tray is not None and self._hide_to_tray():
                    return
                messagebox.showwarning("系统托盘不可用", "无法隐藏到托盘，窗口保持打开。", parent=self)
                return
            # action == "exit"：继续原有退出确认/关闭流程
        self._tray_exit_requested = False
        if self._competition is not None and self._competition.is_alive():
            if self._competition.in_critical_section():
                messagebox.showwarning(
                    "订单处理中",
                    "确认占座或订单核对正在进行。请等待订单结果明确后再关闭窗口。",
                    parent=self,
                )
                return
            if messagebox.askyesno("退出", "任务仍在查询阶段，停止并退出？", parent=self):
                self._close_when_done = True
                self.stop()
            return
        if self._checking_login or self._previewing:
            self._close_when_done = True
            self.state_var.set("当前检查结束后退出")
            return
        self._shutdown()

    def _shutdown(self):
        if self._shutdown_done:
            return
        self._shutdown_done = True
        registry = self.__dict__.get("_task_registry")
        if registry is not None:
            try:
                registry.cancel_all()
            except Exception:
                pass
        tray = self.__dict__.get("_tray")
        if tray is not None:
            try:
                tray.stop()
            except Exception:
                pass
            self._tray = None
        self._save_preferences()
        if self._competition is not None:
            self._competition.stop()
        try:
            self.notifier.close(wait=False, timeout=0.2)
        except Exception:
            pass
        self.destroy()

    def report_callback_exception(self, exc, val, tb):
        import traceback
        text = redact_text("".join(traceback.format_exception(exc, val, tb)))
        _crash_report(text)
        try:
            messagebox.showerror("运行出错", text[-1200:], parent=self)
        except Exception:
            pass


class SaleModeDialog(tk.Toplevel):
    """开售模式设置：确定起售时刻后，由后台待命、校时并在开售时自动冲刺。"""

    def __init__(self, app: App, target: TripTarget):
        super().__init__(app)
        self.app = app
        self.target = target
        self.title("开售模式 · 预约开抢")
        # 原 760×560 小于内部文字与节奏设置所需宽度，改为更宽松且可自由缩放。
        self.geometry("980x690")
        self.minsize(940, 650)
        self.resizable(True, True)
        self.configure(bg=BG)
        self.transient(app)

        cfg = app.sale_cfg
        self.sale_time_var = tk.StringVar(value=cfg["sale_time"])
        self.presale_days_var = tk.StringVar(value=str(int(cfg["presale_days"])))
        travel_date = datetime.datetime.strptime(target.train_date, "%Y-%m-%d").date()
        default_sale_date = estimate_sale_date(travel_date, int(cfg["presale_days"]))
        self.sale_date_var = tk.StringVar(value=default_sale_date.strftime("%Y-%m-%d"))
        self.lead_var = tk.StringVar(value="%g" % float(cfg["sale_lead_seconds"]))
        self.window_var = tk.StringVar(value="%g" % float(cfg["sale_window_seconds"]))
        self.interval_var = tk.StringVar(value="%g" % float(cfg["sale_interval"]))

        header = tk.Frame(self, bg=NAVY, height=64)
        header.pack(fill="x")
        header.pack_propagate(False)
        tk.Label(
            header, text="开售抢票", bg=NAVY, fg="white",
            font=("Microsoft YaHei UI", 15, "bold"),
        ).pack(side="left", padx=(22, 0), pady=16)
        tk.Label(
            header, text="确定起售时间，到点自动查票，开售后继续捡漏", bg=NAVY,
            fg="#BFDBFE", font=("Microsoft YaHei UI", 9),
        ).pack(side="left", padx=(12, 0), pady=(22, 12))

        card = Card(self, padding=(22, 18))
        card.pack(fill="both", expand=True, padx=16, pady=14)
        # 弹窗内容放进可滚动容器：默认窗口增高到完整显示；屏幕较矮时出现滚动条而不是裁剪底部按钮。
        self.sale_scroll = ScrollFrame(card.body, bg=SURFACE, horizontal=True, vertical=True)
        self.sale_scroll.pack(fill="both", expand=True)
        body = self.sale_scroll.inner

        trip_strip = tk.Frame(body, bg=PRIMARY_SOFT)
        trip_strip.pack(fill="x")
        tk.Label(
            trip_strip, text="目标行程", bg=PRIMARY_SOFT, fg=PRIMARY_DARK,
            font=("Microsoft YaHei UI", 9, "bold"), padx=12, pady=10,
        ).pack(side="left")
        tk.Label(
            trip_strip,
            text="%s → %s   ·   %s   ·   共 %d 位乘车人" % (
                target.from_station, target.to_station,
                target.train_date, len(target.passengers),
            ),
            bg=PRIMARY_SOFT, fg=TEXT, font=("Microsoft YaHei UI", 11, "bold"),
        ).pack(side="left", padx=(4, 12), pady=10)

        tk.Label(
            body, text="起售时间", bg=SURFACE, fg=TEXT,
            font=("Microsoft YaHei UI", 11, "bold"),
        ).pack(anchor="w", pady=(16, 8))
        schedule = tk.Frame(body, bg=SURFACE)
        schedule.pack(fill="x")
        for column in range(3):
            schedule.grid_columnconfigure(column, weight=1, uniform="sale_schedule")

        time_col = tk.Frame(schedule, bg=SURFACE)
        time_col.grid(row=0, column=0, sticky="nw", padx=(0, 16))
        tk.Label(
            time_col, text="出发站起售时间", bg=SURFACE, fg=TEXT_SECONDARY,
            font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(anchor="w")
        self.sale_time_picker = TimePicker(time_col, self.sale_time_var)
        self.sale_time_picker.pack(anchor="w", pady=(6, 0))
        tk.Label(
            time_col, text="以 12306 公布为准，例如北京南 12:45。", bg=SURFACE,
            fg=MUTED, font=("Microsoft YaHei UI", 8),
        ).pack(anchor="w", pady=(5, 0))
        ttk.Button(
            time_col, text="查询 12306 起售时间", style="SmallAccent.TButton",
            command=lambda: webbrowser.open("https://www.12306.cn/index/view/infos/sale_time.html"),
        ).pack(anchor="w", pady=(7, 0))

        date_col = tk.Frame(schedule, bg=SURFACE)
        date_col.grid(row=0, column=1, sticky="nw", padx=(0, 16))
        tk.Label(
            date_col, text="开售日期", bg=SURFACE, fg=TEXT_SECONDARY,
            font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(anchor="w")
        ttk.Entry(date_col, textvariable=self.sale_date_var, width=16).pack(
            anchor="w", pady=(6, 0),
        )
        tk.Label(
            date_col, text="默认含当天：乘车日期提前 N−1 天，可修改。", bg=SURFACE,
            fg=MUTED, font=("Microsoft YaHei UI", 8), justify="left",
        ).pack(anchor="w", pady=(5, 0))

        days_col = tk.Frame(schedule, bg=SURFACE)
        days_col.grid(row=0, column=2, sticky="nw")
        tk.Label(
            days_col, text="预售期提前天数", bg=SURFACE, fg=TEXT_SECONDARY,
            font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(anchor="w")
        days_row = tk.Frame(days_col, bg=SURFACE)
        days_row.pack(anchor="w", pady=(6, 0))
        ttk.Spinbox(
            days_row, from_=1, to=60, textvariable=self.presale_days_var, width=6,
        ).pack(side="left")
        tk.Label(
            days_row, text="天", bg=SURFACE, fg=TEXT_SECONDARY,
            font=("Microsoft YaHei UI", 9),
        ).pack(side="left", padx=(6, 10))
        ttk.Button(
            days_row, text="重算日期", style="Small.TButton", command=self._recalculate_date,
        ).pack(side="left")
        tk.Label(
            days_col, text="默认 15 天（含当天）；以 12306 公告为准。", bg=SURFACE,
            fg=MUTED, font=("Microsoft YaHei UI", 8),
        ).pack(anchor="w", pady=(5, 0))

        timing_head = tk.Frame(body, bg=SURFACE)
        timing_head.pack(fill="x", pady=(18, 6))
        tk.Label(
            timing_head, text="待命与冲刺节奏", bg=SURFACE, fg=TEXT,
            font=("Microsoft YaHei UI", 11, "bold"),
        ).pack(side="left")
        tk.Label(
            timing_head, text="单位：秒；冲刺间隔最低 3 秒，遇到限流会自动退避。",
            bg=SURFACE, fg=MUTED, font=("Microsoft YaHei UI", 9),
        ).pack(side="left", padx=(10, 0))

        timing = tk.Frame(body, bg=SURFACE_ALT, highlightbackground=BORDER, highlightthickness=1)
        timing.pack(fill="x")
        timing_inner = tk.Frame(timing, bg=SURFACE_ALT)
        timing_inner.pack(fill="x", padx=14, pady=11)
        for label, variable, low, high, increment, suffix in (
            ("开售前提前查票", self.lead_var, 0, 600, 1, "秒"),
            ("开售冲刺时长", self.window_var, 10, 1800, 1, "秒"),
            ("冲刺查票间隔", self.interval_var, 3, 30, 0.5, "秒"),
        ):
            group = tk.Frame(timing_inner, bg=SURFACE_ALT)
            group.pack(side="left", padx=(0, 28))
            tk.Label(
                group, text=label, bg=SURFACE_ALT, fg=TEXT_SECONDARY,
                font=("Microsoft YaHei UI", 9, "bold"),
            ).pack(anchor="w")
            row = tk.Frame(group, bg=SURFACE_ALT)
            row.pack(anchor="w", pady=(5, 0))
            ttk.Spinbox(
                row, from_=low, to=high, increment=increment,
                textvariable=variable, width=7,
            ).pack(side="left")
            tk.Label(
                row, text=suffix, bg=SURFACE_ALT, fg=MUTED,
                font=("Microsoft YaHei UI", 9),
            ).pack(side="left", padx=(5, 0))

        self.plan_var = tk.StringVar(value="")
        self.expired_var = tk.StringVar(value="")
        plan_box = tk.Frame(body, bg=PRIMARY_SOFT)
        plan_box.pack(fill="x", pady=(14, 0))
        tk.Label(
            plan_box, text="计划预览", bg=PRIMARY_SOFT, fg=PRIMARY_DARK,
            font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(anchor="w", padx=14, pady=(10, 2))
        tk.Label(
            plan_box, textvariable=self.plan_var, bg=PRIMARY_SOFT, fg=TEXT_SECONDARY,
            wraplength=850, justify="left", anchor="w",
            font=("Microsoft YaHei UI", 9),
        ).pack(anchor="w", fill="x", padx=14, pady=(0, 10))

        self.warning_label = tk.Label(
            body, textvariable=self.expired_var, bg=RED_SOFT, fg=RED_DARK,
            font=("Microsoft YaHei UI", 9, "bold"), justify="left", anchor="w",
            wraplength=850, padx=12, pady=8,
        )
        actions = tk.Frame(body, bg=SURFACE)
        actions.pack(fill="x", pady=(14, 0))
        self._actions_frame = actions
        tk.Label(
            actions, text="请保持电脑唤醒、网络稳定、登录有效；冲刺结束后继续常规监控。",
            bg=SURFACE, fg=MUTED, font=("Microsoft YaHei UI", 8),
        ).pack(side="left")
        ttk.Button(
            actions, text="取消", command=self.destroy, style="Ghost.TButton",
        ).pack(side="right")
        ttk.Button(
            actions, text="开始开售抢票", command=self._start, style="Sale.TButton",
        ).pack(side="right", padx=(0, 8))

        for variable in (
            self.sale_time_var, self.presale_days_var, self.sale_date_var,
            self.lead_var, self.window_var, self.interval_var,
        ):
            variable.trace_add("write", self._update_plan)
        self.bind("<Escape>", lambda event: self.destroy())
        self._update_plan()
        self._fit_sale_dialog()
        self.grab_set()

    def _fit_sale_dialog(self):
        """按内容请求尺寸自动调整开售弹窗，并限制在屏幕可用范围内；超出部分交给 sale_scroll。"""
        try:
            self.update_idletasks()
            content_w = max(1, self.sale_scroll.inner.winfo_reqwidth())
            content_h = max(1, self.sale_scroll.inner.winfo_reqheight())
            self.sale_scroll.canvas.configure(width=content_w, height=content_h)
            self.update_idletasks()
            screen_w = self.winfo_screenwidth()
            screen_h = self.winfo_screenheight()
            req_w = max(980, self.winfo_reqwidth())
            req_h = max(700, self.winfo_reqheight())
            avail_w = max(720, screen_w - 40)
            avail_h = max(520, screen_h - 80)
            win_w = min(req_w, avail_w)
            win_h = min(req_h, avail_h)
            try:
                root_x = self.app.winfo_rootx()
                root_y = self.app.winfo_rooty()
                root_w = self.app.winfo_width()
                root_h = self.app.winfo_height()
                x = root_x + max(20, (root_w - win_w) // 2)
                y = root_y + max(20, (root_h - win_h) // 2)
            except Exception:
                x = max(0, (screen_w - win_w) // 2)
                y = max(0, (screen_h - win_h) // 2)
            x = max(0, min(int(x), max(0, screen_w - win_w)))
            y = max(0, min(int(y), max(0, screen_h - win_h)))
            self.geometry("%dx%d+%d+%d" % (win_w, win_h, x, y))
            self.minsize(min(900, win_w), min(540, win_h))
        except tk.TclError:
            pass

    def _recalculate_date(self):
        try:
            days = int(self.presale_days_var.get())
            if not (1 <= days <= 60):
                raise ValueError
            travel = datetime.datetime.strptime(self.target.train_date, "%Y-%m-%d").date()
            self.sale_date_var.set(estimate_sale_date(travel, days).strftime("%Y-%m-%d"))
        except ValueError:
            messagebox.showwarning("提前天数", "提前天数应为 1 到 60 的整数。", parent=self)

    def _parse_timing(self):
        date_text = self.sale_date_var.get().strip()
        sale_time = _valid_clock(self.sale_time_var.get())
        if sale_time is None:
            raise ValueError("请选择有效的出发站起售时间")
        sale_dt = parse_china_datetime(date_text, sale_time)
        lead = float(self.lead_var.get())
        window = float(self.window_var.get())
        interval = float(self.interval_var.get())
        days = int(float(self.presale_days_var.get()))
        if not (0 <= lead <= 600):
            raise ValueError("开售前提前查票秒数应在 0 到 600 之间")
        if not (10 <= window <= 1800):
            raise ValueError("开售冲刺时长应在 10 到 1800 秒之间")
        if not (3 <= interval <= 30):
            raise ValueError("冲刺查票间隔应在 3 到 30 秒之间")
        if not (1 <= days <= 60):
            raise ValueError("提前天数应在 1 到 60 之间")
        return sale_dt, date_text, sale_time, lead, window, interval, days

    def _update_plan(self, *_args):
        try:
            sale_dt, date_text, sale_time, lead, window, interval, days = self._parse_timing()
        except (ValueError, TypeError):
            self.plan_var.set("请检查开售日期、起售时间与节奏参数。")
            self.expired_var.set("")
            if self.warning_label.winfo_manager():
                self.warning_label.pack_forget()
            return
        epoch = sale_dt.timestamp()
        wake = format_china_time(epoch - lead, "%H:%M:%S")
        end = format_china_time(epoch + window, "%H:%M:%S")
        notice = _sale_expired_notice(sale_dt)
        self.expired_var.set(notice)
        if notice:
            if not self.warning_label.winfo_manager():
                self.warning_label.pack(fill="x", pady=(10, 0), before=self._actions_frame)
        elif self.warning_label.winfo_manager():
            self.warning_label.pack_forget()
        self.plan_var.set(
            "计划：%s %s 开售；%s 开始待命查票，开售后冲刺 %g 秒（约至 %s），"
            "冲刺间隔 %g 秒，之后继续常规监控捡漏。\n开售日期按预售期 %d 天（含当天）估算，可直接修改；最终以 12306 公告为准。"
            % (
                date_text, sale_time, wake, window, end, interval, days,
            )
        )

    def _start(self):
        try:
            sale_dt, date_text, sale_time, lead, window, interval, days = self._parse_timing()
        except (ValueError, TypeError) as exc:
            messagebox.showwarning("开售模式配置需调整", str(exc), parent=self)
            return
        notice = _sale_expired_notice(sale_dt)
        if notice:
            if not messagebox.askyesno(
                "开售时间已过，请确认开售日期",
                notice + "\n\n是否仍要按已开售状态继续查询？\n选择「否」将返回修改开售日期。",
                parent=self,
            ):
                return
        self.app.sale_cfg.update({
            "sale_date": sale_dt.strftime("%Y-%m-%d"),
            "sale_time": sale_time,
            "presale_days": days,
            "sale_lead_seconds": lead,
            "sale_window_seconds": window,
            "sale_interval": interval,
        })
        self.app._save_preferences()
        self.destroy()
        self.app.start(MODE_SALE)

    def destroy(self):
        if getattr(self.app, "_sale_dialog", None) is self:
            self.app._sale_dialog = None
        super().destroy()


class PreviewDialog(tk.Toplevel):
    """统一预选列表：可购、候补、未起售车次都可直接点击任意多选。"""

    def __init__(self, app: App, candidates, target: TripTarget, waitlist_items=None, presale_items=None):
        super().__init__(app)
        self.app = app
        self.candidates = list(candidates)
        self.waitlist_items = list(waitlist_items or [])
        self.presale_items = list(presale_items or [])
        self.target = target
        self.entries = []
        self._selected_iids = []
        self._last_click_iid = None
        self.title("可选票预览 · 选择你需要的票")
        self.geometry("1040x640")
        self.minsize(940, 540)
        self.configure(bg=BG)
        self.transient(app)
        presale_count = sum(len(item.get("seats") or []) for item in self.presale_items)
        header = tk.Frame(self, bg=NAVY, height=64)
        header.pack(fill="x")
        header.pack_propagate(False)
        tk.Label(
            header, text="可选票预览", bg=NAVY, fg="white",
            font=("Microsoft YaHei UI", 15, "bold"),
        ).pack(side="left", padx=(22, 0), pady=16)
        tk.Label(
            header, text="%s → %s   ·   %s" % (
                target.from_station, target.to_station, target.train_date
            ),
            bg=NAVY, fg="#D6E4F7", font=("Microsoft YaHei UI", 10),
        ).pack(side="left", padx=(14, 0), pady=(21, 12))
        tk.Label(
            header,
            text="可购 %d · 候补 %d · 未起售 %d" % (
                len(self.candidates), len(self.waitlist_items), presale_count,
            ),
            bg=PRIMARY, fg="white", font=("Microsoft YaHei UI", 9, "bold"),
            padx=10, pady=4,
        ).pack(side="right", padx=22)

        footer = tk.Frame(self, bg=BG)
        footer.pack(side="bottom", fill="x", padx=18, pady=(0, 14))
        tk.Label(
            footer, text="直接点击任意行即可切换选中/取消（支持间隔多选）；Shift 可连选；应用后写入优先车次、席别与开售目标。",
            bg=BG, fg=MUTED, font=("Microsoft YaHei UI", 9),
        ).pack(side="left")
        ttk.Button(
            footer, text="关闭", command=self.destroy, style="Ghost.TButton",
        ).pack(side="right")
        ttk.Button(
            footer, text="应用所选预选（支持多选）", command=self._apply_selected,
            style="Accent.TButton",
        ).pack(side="right", padx=(0, 8))

        card = Card(self, padding=(18, 14))
        card.pack(fill="both", expand=True, padx=16, pady=(14, 8))
        info = tk.Frame(card.body, bg=PRIMARY_SOFT)
        info.pack(fill="x", pady=(0, 10))
        tk.Label(
            info, text="直接单击任意行即可选中或取消，无需按 Ctrl；可任意间隔多选。点击「应用所选预选」生效。",
            bg=PRIMARY_SOFT, fg=TEXT_SECONDARY, font=("Microsoft YaHei UI", 9),
            padx=12, pady=8, anchor="w",
        ).pack(side="left", fill="x", expand=True)
        ttk.Button(
            info, text="清空", command=self._clear_selection, style="Ghost.TButton",
        ).pack(side="right", padx=(0, 8), pady=4)
        ttk.Button(
            info, text="全选", command=self._select_all, style="Ghost.TButton",
        ).pack(side="right", padx=(0, 8), pady=4)
        self.selection_label = tk.Label(
            info, text="已选 0 项", bg=PRIMARY_SOFT, fg=PRIMARY_DARK,
            font=("Microsoft YaHei UI", 9, "bold"), padx=8,
        )
        self.selection_label.pack(side="right")
        if self.waitlist_items:
            wl_frame = tk.Frame(card.body, bg=AMBER_SOFT)
            wl_frame.pack(fill="x", pady=(0, 10))
            examples = "、".join(
                "%s %s" % (ticket.get("train_code", ""), seat)
                for ticket, seat in self.waitlist_items[:6]
            )
            tk.Label(
                wl_frame,
                text=(
                    "另有 %d 个官方候补候选：%s%s。本程序不会自动提交候补，"
                    "请打开 12306 官方 App 或网站手动提交；候补期间建议停止同行程自动占座，避免重复订单。"
                    % (
                        len(self.waitlist_items), examples,
                        " 等" if len(self.waitlist_items) > 6 else "",
                    )
                ),
                bg=AMBER_SOFT, fg=TEXT_SECONDARY, font=("Microsoft YaHei UI", 9),
                padx=12, pady=8, anchor="w", justify="left", wraplength=600,
            ).pack(side="left", fill="x", expand=True)
            ttk.Button(
                wl_frame, text="打开 12306 官网",
                command=lambda: webbrowser.open("https://www.12306.cn/"),
                style="Ghost.TButton",
            ).pack(side="right", padx=8, pady=6)

        holder = tk.Frame(card.body, bg=SURFACE)
        holder.pack(fill="both", expand=True)
        columns = ("train", "route", "depart", "arrive", "duration", "type", "seat", "count", "status")
        self.tree = ttk.Treeview(
            holder, columns=columns, show="headings", selectmode="extended", height=9,
        )
        headings = {
            "train": ("车次", 78), "route": ("实际到发站", 135), "depart": ("出发", 62),
            "arrive": ("到达", 62), "duration": ("历时", 65), "type": ("类型", 78),
            "seat": ("席别", 78), "count": ("余票", 58), "status": ("票务状态", 112),
        }
        for column, (label, width) in headings.items():
            self.tree.heading(column, text=label)
            self.tree.column(column, width=width, anchor="center")
        ybar = ttk.Scrollbar(holder, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=ybar.set)
        ybar.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)

        def route_text(ticket):
            return ticket.get("_route_label") or "%s→%s" % (
                target.from_station, target.to_station,
            )

        for ticket, seat in self.candidates:
            count = int(ticket.get("seats", {}).get(seat, 0) or 0)
            self.entries.append({"kind": "可购", "ticket": ticket, "seat": seat, "sale_time": "", "count": "有" if count >= 999 else str(count)})
        for ticket, seat in self.waitlist_items:
            self.entries.append({"kind": "候补", "ticket": ticket, "seat": seat, "sale_time": "", "count": "候补"})
        for item in self.presale_items:
            ticket = item.get("ticket") or {}
            for seat in item.get("seats") or []:
                self.entries.append({
                    "kind": "未起售", "ticket": ticket, "seat": seat,
                    "sale_time": str(item.get("sale_time") or ""),
                    "count": "未起售",
                })
        for index, entry in enumerate(self.entries):
            ticket, seat, kind = entry["ticket"], entry["seat"], entry["kind"]
            status = ("未起售 %s" % entry["sale_time"]) if kind == "未起售" and entry["sale_time"] else kind
            self.tree.insert(
                "", "end", iid=str(index), values=(
                    ticket.get("train_code", ""),
                    route_text(ticket),
                    ticket.get("start_time", ""),
                    ticket.get("arrive_time", ""),
                    ticket.get("duration", ""),
                    TRAIN_TYPE_LABELS.get(train_type_key(ticket.get("train_code", "")), "其他"),
                    seat, entry["count"], status,
                ),
            )
        self.tree.bind("<ButtonRelease-1>", self._on_tree_click)
        self.tree.bind("<Double-1>", lambda event: self._apply_selected())
        self.protocol("WM_DELETE_WINDOW", self.destroy)
        self.update_idletasks()
        try:
            x = app.winfo_rootx() + max(20, (app.winfo_width() - 1040) // 2)
            y = app.winfo_rooty() + max(20, (app.winfo_height() - 640) // 2)
            self.geometry("1040x640+%d+%d" % (max(0, x), max(0, y)))
        except tk.TclError:
            pass
        self.grab_set()

    def _sync_selection(self):
        valid = [iid for iid in self._selected_iids if iid in set(self.tree.get_children())]
        self._selected_iids = valid
        self.tree.selection_set(tuple(valid))
        try:
            self.selection_label.configure(text="已选 %d 项" % len(valid))
        except tk.TclError:
            pass

    def _toggle_iid(self, iid):
        if iid in self._selected_iids:
            self._selected_iids.remove(iid)
        else:
            self._selected_iids.append(iid)

    def _on_tree_click(self, event):
        if self.tree.identify_region(event.x, event.y) not in ("cell", "tree"):
            return "break"
        iid = self.tree.identify_row(event.y)
        if not iid:
            return "break"
        if (getattr(event, "state", 0) & 0x0001) and self._last_click_iid in list(self.tree.get_children()):
            all_ids = list(self.tree.get_children())
            try:
                a = all_ids.index(self._last_click_iid)
                b = all_ids.index(iid)
                for item in all_ids[min(a, b):max(a, b) + 1]:
                    if item not in self._selected_iids:
                        self._selected_iids.append(item)
            except ValueError:
                self._toggle_iid(iid)
        else:
            self._toggle_iid(iid)
        self._last_click_iid = iid
        self._sync_selection()
        return "break"

    def _select_all(self):
        self._selected_iids = list(self.tree.get_children())
        self._sync_selection()

    def _clear_selection(self):
        self._selected_iids = []
        self._sync_selection()

    def _apply_selected(self):
        selection = list(self._selected_iids) if self._selected_iids else list(self.tree.selection())
        if not selection:
            messagebox.showinfo("请选择", "请先在列表中点击选择至少一个车次与席别组合（可任意间隔多选）。", parent=self)
            return
        chosen = [self.entries[int(i)] for i in selection if i.isdigit() and int(i) < len(self.entries)]
        if not chosen:
            return
        self.app.apply_candidates([
            (entry["ticket"], entry["seat"], entry["kind"], entry["sale_time"])
            for entry in chosen
        ])
        self.destroy()

    def destroy(self):
        if getattr(self.app, "_preview_dialog", None) is self:
            self.app._preview_dialog = None
        super().destroy()


class CalendarDialog(tk.Toplevel):
    """月历式日期选择器：支持翻月、禁用过去日期和快捷日期。"""

    WEEKDAYS = ("一", "二", "三", "四", "五", "六", "日")

    def __init__(self, app: App, initial: datetime.date):
        super().__init__(app)
        self.app = app
        self._selected = initial
        self._view = initial.replace(day=1)
        self.title("选择乘车日期")
        self.resizable(False, False)
        self.configure(bg=BG)
        self.transient(app)

        header = tk.Frame(self, bg=NAVY, height=54)
        header.pack(fill="x")
        header.pack_propagate(False)
        tk.Label(
            header, text="选择乘车日期", bg=NAVY, fg="white",
            font=("Microsoft YaHei UI", 13, "bold"),
        ).pack(side="left", padx=16, pady=12)

        card = tk.Frame(self, bg=CARD, highlightbackground="#d7e0ec", highlightthickness=1)
        card.pack(fill="both", expand=True, padx=12, pady=12)
        nav = tk.Frame(card, bg=CARD)
        nav.pack(fill="x", padx=12, pady=(10, 4))
        ttk.Button(nav, text="◀ 上月", width=8, command=lambda: self._shift(-1)).pack(side="left")
        self.month_var = tk.StringVar()
        tk.Label(
            nav, textvariable=self.month_var, bg=CARD, fg=NAVY,
            font=("Microsoft YaHei UI", 12, "bold"),
        ).pack(side="left", expand=True)
        ttk.Button(nav, text="下月 ▶", width=8, command=lambda: self._shift(1)).pack(side="right")

        weekdays = tk.Frame(card, bg=CARD)
        weekdays.pack(fill="x", padx=12, pady=(6, 2))
        for column, label in enumerate(self.WEEKDAYS):
            tk.Label(
                weekdays, text=label, bg=CARD, fg=MUTED, width=5,
                font=("Microsoft YaHei UI", 9, "bold"),
            ).grid(row=0, column=column, padx=2, pady=2)

        self.days_frame = tk.Frame(card, bg=CARD)
        self.days_frame.pack(fill="both", expand=True, padx=12, pady=4)

        quick = tk.Frame(card, bg=CARD)
        quick.pack(fill="x", padx=12, pady=(8, 10))
        ttk.Label(quick, text="快捷选择", style="Card.TLabel").pack(side="left", padx=(0, 6))
        ttk.Button(quick, text="今天", command=lambda: self._quick(0)).pack(side="left", padx=3)
        ttk.Button(quick, text="明天", command=lambda: self._quick(1)).pack(side="left", padx=3)
        ttk.Button(quick, text="一周后", command=lambda: self._quick(7)).pack(side="left", padx=3)
        ttk.Button(quick, text="关闭", command=self.destroy).pack(side="right")

        self.bind("<Escape>", lambda event: self.destroy())
        self._render()
        self.update_idletasks()
        try:
            self.geometry("+%d+%d" % (
                app.winfo_rootx() + 220, app.winfo_rooty() + 120,
            ))
        except tk.TclError:
            pass
        self.grab_set()

    def _render(self):
        for child in self.days_frame.winfo_children():
            child.destroy()
        self.month_var.set("%d 年 %02d 月" % (self._view.year, self._view.month))
        today = datetime.date.today()
        weeks = calendar.Calendar(firstweekday=0).monthdayscalendar(
            self._view.year, self._view.month
        )
        for row, week in enumerate(weeks):
            for column, day in enumerate(week):
                if day == 0:
                    tk.Label(self.days_frame, text="", bg=CARD, width=5).grid(
                        row=row, column=column, padx=2, pady=2
                    )
                    continue
                current = datetime.date(self._view.year, self._view.month, day)
                if current < today:
                    tk.Label(
                        self.days_frame, text=str(day), bg=CARD, fg="#cbd5e1", width=4,
                        font=("Microsoft YaHei UI", 10),
                    ).grid(row=row, column=column, padx=2, pady=2, ipady=4)
                    continue
                if current == self._selected:
                    bg, fg = PRIMARY, "white"
                elif current == today:
                    bg, fg = "#dbeafe", PRIMARY
                else:
                    bg, fg = "#f8fafc", "#1e293b"
                tk.Button(
                    self.days_frame, text=str(day), width=4, bg=bg, fg=fg,
                    activebackground="#bfdbfe", activeforeground="#0f172a",
                    relief="flat", bd=0, cursor="hand2",
                    font=("Microsoft YaHei UI", 10),
                    command=lambda chosen=current: self._choose(chosen),
                ).grid(row=row, column=column, padx=2, pady=2, ipady=3)

    def _shift(self, delta: int):
        month = self._view.month + delta
        year = self._view.year
        if month < 1:
            year -= 1
            month = 12
        elif month > 12:
            year += 1
            month = 1
        self._view = datetime.date(year, month, 1)
        self._render()

    def _choose(self, chosen: datetime.date):
        self.app.date_var.set(chosen.strftime("%Y-%m-%d"))
        self.app.state_var.set("乘车日期已选择：%s" % chosen.strftime("%Y-%m-%d"))
        self.destroy()

    def _quick(self, days: int):
        self._choose(datetime.date.today() + datetime.timedelta(days=days))

    def destroy(self):
        if getattr(self.app, "_date_dialog", None) is self:
            self.app._date_dialog = None
        super().destroy()


class AccountManagerDialog(tk.Toplevel):
    """本地账号管理：查看绑定状态，并可移除不再使用的本地缓存。"""

    def __init__(self, app: App):
        super().__init__(app)
        self.app = app
        self.title("管理本地账号")
        self.resizable(False, False)
        self.configure(bg=CARD)
        ttk.Label(
            self, style="Card.TLabel", wraplength=470, justify="left",
            text="每个 12306 账号只能绑定一个本地账号，本地账号也只能登录一个人。\n"
                 "移除只删除本机保存的 Cookie，不会注销 12306 账号，也不会删除订单记录。",
        ).pack(padx=18, pady=(14, 8), anchor="w")
        self.rows = ttk.Frame(self, style="Card.TFrame")
        self.rows.pack(fill="x", padx=16, pady=4)
        ttk.Button(self, text="关闭", command=self._close).pack(pady=(6, 12))
        self.protocol("WM_DELETE_WINDOW", self._close)
        self._render()

    def _render(self):
        for child in self.rows.winfo_children():
            child.destroy()
        accounts = list_accounts()
        if not accounts:
            ttk.Label(
                self.rows, text="本机还没有保存账号。", style="Muted.TLabel",
            ).pack(pady=8)
            return
        for name, _ in accounts:
            row = ttk.Frame(self.rows, style="Card.TFrame")
            row.pack(fill="x", pady=3)
            status = self.app.account_status.get(name, "未检查")
            ttk.Label(
                row, text="%s  [%s]" % (name, status), style="Card.TLabel",
            ).pack(side="left")
            ttk.Button(
                row, text="移除", style="Danger.TButton",
                command=lambda account=name: self._remove(account),
            ).pack(side="right")

    def _remove(self, name: str):
        if not messagebox.askyesno(
            "移除本地账号",
            "确定移除本地保存的账号「%s」吗？\n\n"
            "只删除本机 Cookie 缓存，不会注销 12306 账号。" % name,
            parent=self,
        ):
            return
        try:
            backup = archive_account(name, reason="manual")
        except Exception as exc:
            messagebox.showerror("移除失败", redact_text(exc), parent=self)
            return
        self.app.on_accounts_changed()
        self._render()
        if backup:
            self.app.log("已从账号列表移除本地账号「%s」，原缓存已备份到 %s" % (name, backup))

    def _close(self):
        if self.app._account_dialog is self:
            self.app._account_dialog = None
        self.destroy()


class QrDialog(tk.Toplevel):
    """二维码窗口：网络与轮询在线程，Tk 控件只由主线程队列事件驱动。"""

    def __init__(self, app: App, name: str):
        super().__init__(app)
        self.app = app
        self.name = name
        self._gen = 0
        self._closed = False
        self._img = None
        self._qr = None
        self._events: "queue.Queue" = queue.Queue()
        self.title("扫码登录 - %s" % name)
        self.resizable(False, False)
        self.configure(bg=CARD)
        self.status_var = tk.StringVar(value="正在生成二维码 ...")
        self.img_label = ttk.Label(self, text="", style="Card.TLabel")
        self.img_label.pack(padx=24, pady=14)
        ttk.Label(
            self, textvariable=self.status_var, style="Card.TLabel",
            wraplength=440, justify="center",
        ).pack(padx=10)
        buttons = ttk.Frame(self, style="Card.TFrame")
        buttons.pack(pady=10)
        ttk.Button(buttons, text="刷新二维码", command=self.refresh).pack(side="left", padx=4)
        ttk.Button(buttons, text="取消", command=self._cancel).pack(side="left", padx=4)
        self.protocol("WM_DELETE_WINDOW", self._cancel)
        self.after(80, self._drain)
        self.refresh()

    def refresh(self):
        self._gen += 1
        gen = self._gen
        self.status_var.set("正在生成二维码 ...")
        self.img_label.configure(image="")
        threading.Thread(
            target=self._create_worker, args=(gen,),
            name="ticket-qr-create", daemon=True,
        ).start()

    def _create_worker(self, gen):
        qr = None
        try:
            qr = QrLogin()
            info = qr.create()
        except Exception as exc:
            if qr is not None:
                qr.close()
            self._events.put(("error", gen, "生成二维码失败：%s" % redact_text(exc)))
            return
        if self._closed or gen != self._gen:
            qr.close()
            return
        self._events.put(("ready", gen, qr, info))
        self._poll_worker(gen, qr)

    def _poll_worker(self, gen, qr):
        try:
            while not self._closed and gen == self._gen:
                try:
                    result = qr.poll()
                except Exception as exc:
                    self._events.put(("error", gen, "轮询异常：%s" % redact_text(exc)))
                    return
                if self._closed or gen != self._gen:
                    return
                state = result["state"]
                if state == STATE_SCANNED:
                    self._events.put(("status", gen, "已扫码，请在手机上点击确认 ..."))
                elif state == STATE_EXPIRED:
                    self._events.put(("expired", gen))
                    return
                elif state == STATE_OK:
                    try:
                        exchange = qr.exchange()
                        if self._closed or gen != self._gen:
                            return
                        save_logged_in_account(
                            self.name, exchange["cookie"], exchange.get("identity")
                        )
                        self._events.put(("done", gen, exchange))
                    except AccountBindingError as exc:
                        self._events.put(("error", gen, "账号未保存：%s" % redact_text(exc)))
                    except Exception as exc:
                        self._events.put(("error", gen, "登录失败：%s" % redact_text(exc)))
                    return
                time.sleep(2)
        finally:
            qr.close()

    def _drain(self):
        if self._closed or not self.winfo_exists():
            return
        try:
            while True:
                event = self._events.get_nowait()
                kind, gen = event[0], event[1]
                if gen != self._gen:
                    continue
                if kind == "ready":
                    qr, info = event[2], event[3]
                    self._qr = qr
                    try:
                        self._img = tk.PhotoImage(data=base64.b64decode(info["image_b64"]))
                    except Exception as exc:
                        self.status_var.set("二维码图片解析失败：%s" % redact_text(exc))
                        continue
                    self.img_label.configure(image=self._img)
                    self.status_var.set("请用 12306 App 扫码并确认登录")
                elif kind == "status":
                    self.status_var.set(event[2])
                elif kind == "expired":
                    self.status_var.set("二维码已过期，点「刷新二维码」")
                elif kind == "error":
                    self.status_var.set(event[2])
                elif kind == "done":
                    exchange = event[2]
                    self.status_var.set(
                        "登录成功%s" % ("：" + exchange["username"] if exchange.get("username") else "")
                    )
                    self.app.on_qr_success(self.name)
                    self._finish_close()
                    return
        except queue.Empty:
            pass
        self.after(80, self._drain)

    def _finish_close(self):
        self._closed = True
        self._gen += 1
        if self.app._qr_dialog is self:
            self.app._qr_dialog = None
        self.destroy()

    def _cancel(self):
        self._finish_close()


def _crash_report(text: str):
    try:
        os.makedirs(os.path.join(HERE, "cache"), exist_ok=True)
        path = os.path.join(HERE, "cache", "app_error.log")
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("[%s]\n%s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), redact_text(text)))
    except Exception:
        pass


from scenario_dialog import ScenarioDialog  # noqa: E402,F401


def main():
    import traceback
    lock = SingleInstanceLock()
    if not lock.acquire():
        # 已有实例在运行：只唤起原窗口，本进程直接退出，避免两个引擎同时抢票。
        activate_existing_window()
        return
    try:
        App().mainloop()
    except Exception:
        tb = traceback.format_exc()
        _crash_report(tb)
        try:
            messagebox.showerror("12306 智能选票助手 - 启动失败", redact_text(tb[-1200:]))
        except Exception:
            pass
        raise
    finally:
        lock.release()


if __name__ == "__main__":
    main()
