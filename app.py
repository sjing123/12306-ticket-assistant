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

from credentials import (
    archive_account, list_accounts, quarantine_duplicate_accounts, safe_account_name,
)
from domain import (
    MODE_BUY, MODE_SALE, MODE_VALIDATE, MODE_WATCH, OUTCOME_AUTH, OUTCOME_ERROR, OUTCOME_EXHAUSTED,
    OUTCOME_ORDERED, OUTCOME_STOPPED, OUTCOME_UNCERTAIN, OUTCOME_VALIDATED,
    SEAT_CHOICES, SUCCESS_STOP_ALL, SUCCESS_STOP_GROUP, SUCCESS_STOP_NONE,
    SUCCESS_STOP_POLICIES, TICKET_TYPES, TRAIN_SORT_CODES, TRAIN_SORT_LABELS,
    TRAIN_TYPE_CODES, TRAIN_TYPE_LABELS, RunnerJob, RuntimePolicy, TripTarget,
)
from engine import TaskCoordinator
from errors import AccountBindingError, AuthExpired
from login_qr import (
    QrLogin, STATE_EXPIRED, STATE_OK, STATE_SCANNED, resolve_account_identity,
    save_logged_in_account, verify_cookie,
)
from logging_utils import account_prefix, configure_logging, redact_text
from notify import AsyncNotifier
from query import (
    discover_query_path, list_candidates, query, train_type_key,
)
from session import RailSession
from settings import read_notify_config
from server_clock import format_china_time, parse_china_datetime, sale_start_datetime
from state import OrderJournal
from station import code_of, load_stations
from runtime_paths import app_dir, resource_dir

HERE = app_dir()
RESOURCE_DIR = resource_dir()
CONFIG_FILE = os.path.join(HERE, "config.yaml")
LOG_DIR = os.path.join(HERE, "cache", "logs")
PREF_FILE = os.path.join(HERE, "cache", "ui_preferences.json")

BG = "#eef2f7"
CARD = "#ffffff"
NAVY = "#123a63"
PRIMARY = "#2563eb"
MUTED = "#64748b"
GREEN = "#0f766e"
RED = "#b91c1c"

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


def _build_target(snapshot: dict, stations: dict, mode: str):
    """从界面或账号绑定快照构建 TripTarget；不直接依赖 Tk 控件。"""
    if not isinstance(snapshot, dict):
        raise ValueError("行程配置格式无效")
    frm = str(snapshot.get("from_station") or "").strip()
    to = str(snapshot.get("to_station") or "").strip()
    date_text = str(snapshot.get("train_date") or "").strip()
    if not frm or not to:
        raise ValueError("请填写出发站和到达站")
    try:
        from_code = code_of(frm, stations)
        to_code = code_of(to, stations)
    except KeyError as exc:
        raise ValueError(str(exc))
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
        self.title("12306 智能选票助手")
        self.geometry("1180x850")
        self.minsize(1080, 760)
        self.configure(bg=BG)
        self.prefs = load_ui_preferences()

        self.events: "queue.Queue" = queue.Queue()
        self.account_cookies: dict[str, str] = {}
        self.account_targets: dict[str, dict] = dict(self.prefs.get("account_targets") or {})
        self.account_vars: dict[str, tk.BooleanVar] = {}
        self.account_status: dict[str, str] = {}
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
        self._remaining = 0
        self._qr_dialog: QrDialog | None = None
        self._account_dialog: AccountManagerDialog | None = None
        self._preview_dialog: PreviewDialog | None = None
        self._date_dialog: CalendarDialog | None = None

        self._log = configure_logging(
            LOG_DIR, gui_callback=lambda line: self.events.put(("log", line))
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
        self.after(120, self._drain_events)
        self.after(400, self.check_login)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    # ---------------- 样式与界面 ----------------

    def _configure_styles(self):
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        base_font = ("Microsoft YaHei UI", 10)
        style.configure(".", font=base_font, background=BG, foreground="#1e293b")
        style.configure("TFrame", background=BG)
        style.configure("Card.TFrame", background=CARD)
        style.configure("TLabel", background=BG, foreground="#1e293b")
        style.configure("Card.TLabel", background=CARD, foreground="#1e293b")
        style.configure("Muted.TLabel", background=CARD, foreground=MUTED)
        style.configure("Status.TLabel", background=CARD, foreground=GREEN,
                        font=("Microsoft YaHei UI", 10, "bold"))
        style.configure("TLabelframe", background=CARD, bordercolor="#d7e0ec",
                        relief="solid", borderwidth=1)
        style.configure("TLabelframe.Label", background=CARD, foreground=NAVY,
                        font=("Microsoft YaHei UI", 10, "bold"))
        style.configure("TButton", padding=(10, 6), background="#e7eef8",
                        foreground=NAVY, borderwidth=0)
        style.map("TButton",
                  background=[("active", "#d8e5f7"), ("disabled", "#f1f5f9")],
                  foreground=[("disabled", "#94a3b8")])
        style.configure("Accent.TButton", padding=(12, 7), background=PRIMARY,
                        foreground="white", font=("Microsoft YaHei UI", 10, "bold"))
        style.map("Accent.TButton",
                  background=[("active", "#1d4ed8"), ("disabled", "#93c5fd")])
        style.configure("Success.TButton", padding=(12, 7), background=GREEN,
                        foreground="white", font=("Microsoft YaHei UI", 10, "bold"))
        style.map("Success.TButton",
                  background=[("active", "#115e59"), ("disabled", "#99f6e4")])
        style.configure("Sale.TButton", padding=(12, 7), background="#d97706",
                        foreground="white", font=("Microsoft YaHei UI", 10, "bold"))
        style.map("Sale.TButton",
                  background=[("active", "#b45309"), ("disabled", "#fcd34d")])
        style.configure("Danger.TButton", padding=(10, 6), background="#fee2e2",
                        foreground=RED)
        style.map("Danger.TButton",
                  background=[("active", "#fecaca"), ("disabled", "#f8fafc")],
                  foreground=[("disabled", "#94a3b8")])
        style.configure("TCheckbutton", background=CARD)
        style.configure("TRadiobutton", background=CARD)
        style.configure("TEntry", fieldbackground="white", padding=4)
        style.configure("TCombobox", padding=4)
        style.configure("TSpinbox", padding=4)
        style.configure("Treeview", rowheight=28, background="white",
                        fieldbackground="white", foreground="#0f172a")
        style.configure("Treeview.Heading", background="#e2e8f0",
                        foreground=NAVY, font=("Microsoft YaHei UI", 10, "bold"))
        style.map("Treeview", background=[("selected", "#bfdbfe")],
                  foreground=[("selected", "#0f172a")])

    def _build_ui(self):
        self._build_header()
        self._build_account_bar()
        self._build_action_bar()
        self.notebook = ttk.Notebook(self)
        self.notebook.pack(fill="both", expand=True, padx=12, pady=(0, 10))
        self.tab_trip = ttk.Frame(self.notebook, style="Card.TFrame", padding=14)
        self.tab_people = ttk.Frame(self.notebook, style="Card.TFrame", padding=14)
        self.tab_log = ttk.Frame(self.notebook, style="Card.TFrame", padding=10)
        self.tab_tasks = ttk.Frame(self.notebook, style="Card.TFrame", padding=10)
        self.notebook.add(self.tab_trip, text="  ① 行程与选票条件  ")
        self.notebook.add(self.tab_people, text="  ② 席别优先级与乘车人  ")
        self.notebook.add(self.tab_log, text="  ③ 运行日志  ")
        self.notebook.add(self.tab_tasks, text="  ④ 任务状态  ")
        self._build_trip_tab()
        self._build_people_tab()
        self._build_log_tab()
        self._build_tasks_tab()
        self._render_accounts()
        self._render_seat_list()
        self._render_contacts([])

    def _build_header(self):
        header = tk.Frame(self, bg=NAVY, height=66)
        header.pack(fill="x")
        header.pack_propagate(False)
        left = tk.Frame(header, bg=NAVY)
        left.pack(side="left", padx=18, pady=9)
        tk.Label(left, text="12306 智能选票助手", bg=NAVY, fg="white",
                 font=("Microsoft YaHei UI", 18, "bold")).pack(side="left")
        tk.Label(left, text="  余票监控 · 自主选票 · 安全下单", bg=NAVY,
                 fg="#bfdbfe", font=("Microsoft YaHei UI", 10)).pack(side="left", padx=(8, 0), pady=(7, 0))
        tk.Label(header, text="先选所需，再自动守候", bg=NAVY, fg="#dbeafe",
                 font=("Microsoft YaHei UI", 10)).pack(side="right", padx=18)

    def _build_account_bar(self):
        frame = ttk.LabelFrame(self, text="账号 · 扫码登录与登录态", padding=(10, 6))
        frame.pack(fill="x", padx=12, pady=8)
        row = ttk.Frame(frame, style="Card.TFrame")
        row.pack(fill="x", pady=(0, 4))
        self.qr_btn = ttk.Button(row, text="扫码登录 / 刷新账号", command=self.open_qr_dialog)
        self.qr_btn.pack(side="left")
        self.login_btn = ttk.Button(row, text="检查登录并读取联系人", command=self.check_login)
        self.login_btn.pack(side="left", padx=6)
        self.manage_btn = ttk.Button(row, text="管理本地账号", command=self.open_account_manager)
        self.manage_btn.pack(side="left")
        self.login_var = tk.StringVar(value="登录态：未检查")
        ttk.Label(row, textvariable=self.login_var, style="Card.TLabel").pack(side="left", padx=10)
        ttk.Label(row, text="每个 12306 账号仅绑定一个本地账号 · Cookie 本机 DPAPI 加密",
                  style="Muted.TLabel").pack(side="right")
        self.account_inner = ttk.Frame(frame, style="Card.TFrame")
        self.account_inner.pack(fill="x")

    def _build_action_bar(self):
        bar = ttk.Frame(self)
        bar.pack(side="bottom", fill="x", padx=12, pady=(0, 10))
        card = tk.Frame(bar, bg=CARD, highlightbackground="#d7e0ec", highlightthickness=1)
        card.pack(fill="x")
        row = tk.Frame(card, bg=CARD)
        row.pack(fill="x", padx=12, pady=8)
        tk.Label(row, text="轮询间隔（秒）", bg=CARD, fg="#1e293b").pack(side="left")
        self.interval_var = tk.StringVar(value=str(self.prefs["interval"]))
        ttk.Spinbox(row, from_=3, to=60, textvariable=self.interval_var, width=6).pack(side="left", padx=(5, 12))
        tk.Label(row, text="成功策略", bg=CARD, fg="#1e293b").pack(side="left")
        self.success_policy_var = tk.StringVar(
            value=SUCCESS_POLICY_LABELS.get(
                self.prefs.get("success_policy", SUCCESS_STOP_GROUP),
                SUCCESS_POLICY_LABELS[SUCCESS_STOP_GROUP],
            )
        )
        ttk.Combobox(
            row, textvariable=self.success_policy_var,
            values=[SUCCESS_POLICY_LABELS[code] for code in SUCCESS_STOP_POLICIES],
            state="readonly", width=18,
        ).pack(side="left", padx=(5, 12))
        tk.Label(row, text="订单上限", bg=CARD, fg="#1e293b").pack(side="left")
        self.max_orders_var = tk.StringVar(value=str(self.prefs.get("max_orders", 0)))
        ttk.Spinbox(row, from_=0, to=999, textvariable=self.max_orders_var, width=4).pack(
            side="left", padx=(5, 2)
        )
        tk.Label(row, text="0=不限", bg=CARD, fg=MUTED).pack(side="left", padx=(0, 8))
        self.stop_btn = ttk.Button(row, text="停止", command=self.stop, style="Danger.TButton", state="disabled")
        self.stop_btn.pack(side="right", padx=(6, 0))
        self.buy_btn = ttk.Button(row, text="立即开抢", command=lambda: self.start(MODE_BUY), style="Success.TButton")
        self.buy_btn.pack(side="right", padx=(6, 0))
        self.sale_btn = ttk.Button(row, text="开售模式", command=self.open_sale_mode, style="Sale.TButton")
        self.sale_btn.pack(side="right", padx=(6, 0))
        self.watch_btn = ttk.Button(row, text="开始监控", command=lambda: self.start(MODE_WATCH))
        self.watch_btn.pack(side="right", padx=(6, 0))
        self.preview_btn = ttk.Button(row, text="查询可选票", command=self.preview_tickets, style="Accent.TButton")
        self.preview_btn.pack(side="right", padx=(6, 0))
        self.state_var = tk.StringVar(value="就绪：设置选票条件后，可先查询可选票")
        ttk.Label(card, textvariable=self.state_var, style="Status.TLabel").pack(anchor="w", padx=14, pady=(0, 6))

    def _build_trip_tab(self):
        left = ttk.LabelFrame(self.tab_trip, text="行程与车次范围", padding=12)
        left.pack(side="left", fill="both", expand=True, padx=(0, 7))
        right = ttk.LabelFrame(self.tab_trip, text="时间、类型与排序", padding=12)
        right.pack(side="left", fill="both", expand=True, padx=(7, 0))
        left.columnconfigure(1, weight=1)
        left.columnconfigure(3, weight=1)

        ttk.Label(left, text="出发站", style="Card.TLabel").grid(row=0, column=0, sticky="w", pady=7)
        self.from_var = tk.StringVar(value=self.prefs["from_station"])
        ttk.Combobox(left, textvariable=self.from_var, values=self.station_names,
                     width=13).grid(row=0, column=1, sticky="ew", padx=(6, 16), pady=7)
        ttk.Label(left, text="到达站", style="Card.TLabel").grid(row=0, column=2, sticky="w", pady=7)
        self.to_var = tk.StringVar(value=self.prefs["to_station"])
        ttk.Combobox(left, textvariable=self.to_var, values=self.station_names,
                     width=13).grid(row=0, column=3, sticky="ew", padx=(6, 0), pady=7)

        ttk.Label(left, text="乘车日期", style="Card.TLabel").grid(row=1, column=0, sticky="w", pady=7)
        dates = [(datetime.date.today() + datetime.timedelta(days=i)).strftime("%Y-%m-%d")
                 for i in range(1, 31)]
        self.date_var = tk.StringVar(value=self.prefs["train_date"])
        date_holder = ttk.Frame(left, style="Card.TFrame")
        date_holder.grid(row=1, column=1, sticky="ew", padx=(6, 16), pady=7)
        ttk.Combobox(date_holder, textvariable=self.date_var, values=dates,
                     width=11).pack(side="left", fill="x", expand=True)
        ttk.Button(date_holder, text="日历", width=5,
                   command=self.open_date_picker).pack(side="left", padx=(4, 0))
        ttk.Label(left, text="优先车次", style="Card.TLabel").grid(row=1, column=2, sticky="w", pady=7)
        self.trains_var = tk.StringVar(value=self.prefs["trains"])
        ttk.Entry(left, textvariable=self.trains_var).grid(row=1, column=3, sticky="ew", padx=(6, 0), pady=7)

        ttk.Label(left, text="排除车次", style="Card.TLabel").grid(row=2, column=0, sticky="w", pady=7)
        self.exclude_var = tk.StringVar(value=self.prefs["exclude_trains"])
        ttk.Entry(left, textvariable=self.exclude_var).grid(row=2, column=1, columnspan=3,
                                                           sticky="ew", padx=(6, 0), pady=7)
        ttk.Label(
            left, style="Muted.TLabel", wraplength=450, justify="left",
            text="多个车次用逗号或空格分隔。优先车次按填写顺序匹配；留空时按右侧排序规则选择。排除车次优先于其他条件。",
        ).grid(row=3, column=0, columnspan=4, sticky="w", pady=(8, 0))

        self.time_mode_var = tk.StringVar(value=self.prefs["time_mode"])
        mode_row = ttk.Frame(right, style="Card.TFrame")
        mode_row.grid(row=0, column=0, columnspan=4, sticky="w", pady=(0, 6))
        ttk.Label(mode_row, text="时间匹配方式", style="Card.TLabel").pack(side="left", padx=(0, 8))
        ttk.Radiobutton(
            mode_row, text="具体时刻（推荐）", value="exact",
            variable=self.time_mode_var, command=self._on_time_mode_change,
        ).pack(side="left", padx=4)
        ttk.Radiobutton(
            mode_row, text="时间段范围", value="range",
            variable=self.time_mode_var, command=self._on_time_mode_change,
        ).pack(side="left", padx=4)

        self.depart_from_var = tk.StringVar(value=self.prefs["depart_from"])
        self.depart_to_var = tk.StringVar(value=self.prefs["depart_to"])
        self.arrive_from_var = tk.StringVar(value=self.prefs["arrive_from"])
        self.arrive_to_var = tk.StringVar(value=self.prefs["arrive_to"])

        self.time_panel = ttk.Frame(right, style="Card.TFrame")
        self.time_panel.grid(row=1, column=0, columnspan=4, sticky="ew", pady=(0, 4))
        self.time_panel.columnconfigure(0, weight=1)

        # 主模式：直接填目标出发/到达时刻，再按容差换算成匹配区间。
        self.exact_frame = ttk.Frame(self.time_panel, style="Card.TFrame")
        self.exact_frame.grid(row=0, column=0, sticky="ew")
        self.depart_enabled_var = tk.BooleanVar(value=bool(self.prefs["depart_enabled"]))
        ttk.Checkbutton(
            self.exact_frame, text="限定出发", variable=self.depart_enabled_var,
            command=self._sync_exact_controls,
        ).grid(row=0, column=0, sticky="w", pady=5)
        self.depart_at_var = tk.StringVar(value=self.prefs["depart_at"])
        self.depart_at_picker = TimePicker(self.exact_frame, self.depart_at_var)
        self.depart_at_picker.grid(row=0, column=1, sticky="w", padx=(8, 12), pady=5)
        ttk.Label(self.exact_frame, text="目标出发，允许", style="Card.TLabel").grid(
            row=0, column=2, sticky="w", pady=5
        )
        self.depart_tolerance_var = tk.StringVar(
            value=TOLERANCE_LABELS[self.prefs["depart_tolerance"]]
        )
        self.depart_tol_box = ttk.Combobox(
            self.exact_frame, textvariable=self.depart_tolerance_var,
            values=[label for label, _ in TOLERANCE_OPTIONS], state="readonly", width=17,
        )
        self.depart_tol_box.grid(row=0, column=3, sticky="w", padx=(6, 0), pady=5)

        self.arrive_enabled_var = tk.BooleanVar(value=bool(self.prefs["arrive_enabled"]))
        ttk.Checkbutton(
            self.exact_frame, text="限定到达", variable=self.arrive_enabled_var,
            command=self._sync_exact_controls,
        ).grid(row=1, column=0, sticky="w", pady=5)
        self.arrive_at_var = tk.StringVar(value=self.prefs["arrive_at"])
        self.arrive_at_picker = TimePicker(self.exact_frame, self.arrive_at_var)
        self.arrive_at_picker.grid(row=1, column=1, sticky="w", padx=(8, 12), pady=5)
        ttk.Label(self.exact_frame, text="目标到达，允许", style="Card.TLabel").grid(
            row=1, column=2, sticky="w", pady=5
        )
        self.arrive_tolerance_var = tk.StringVar(
            value=TOLERANCE_LABELS[self.prefs["arrive_tolerance"]]
        )
        self.arrive_tol_box = ttk.Combobox(
            self.exact_frame, textvariable=self.arrive_tolerance_var,
            values=[label for label, _ in TOLERANCE_OPTIONS], state="readonly", width=17,
        )
        self.arrive_tol_box.grid(row=1, column=3, sticky="w", padx=(6, 0), pady=5)

        # 可选模式：原有时间段范围选择，保留给需要宽窗口的用户。
        self.range_frame = ttk.Frame(self.time_panel, style="Card.TFrame")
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

        type_row = ttk.Frame(right, style="Card.TFrame")
        type_row.grid(row=2, column=0, columnspan=4, sticky="w", pady=(10, 4))
        ttk.Label(type_row, text="首选类型", style="Card.TLabel").pack(side="left", padx=(0, 8))
        for code in TRAIN_TYPE_CODES:
            var = tk.BooleanVar(value=(code in self.prefs["train_types"]))
            self.train_type_vars[code] = var
            ttk.Checkbutton(type_row, text=TRAIN_TYPE_LABELS[code], variable=var).pack(side="left", padx=4)

        sort_row = ttk.Frame(right, style="Card.TFrame")
        sort_row.grid(row=3, column=0, columnspan=4, sticky="w", pady=(10, 0))
        ttk.Label(sort_row, text="无优先名单时排序", style="Card.TLabel").pack(side="left", padx=(0, 8))
        self.sort_var = tk.StringVar(value=TRAIN_SORT_LABELS[self.prefs["sort_by"]])
        ttk.Combobox(sort_row, textvariable=self.sort_var, state="readonly",
                     values=[TRAIN_SORT_LABELS[code] for code in TRAIN_SORT_CODES],
                     width=18).pack(side="left")
        self.time_hint_var = tk.StringVar(value="")
        ttk.Label(
            right, textvariable=self.time_hint_var,
            style="Muted.TLabel", wraplength=470, justify="left",
        ).grid(row=4, column=0, columnspan=4, sticky="w", pady=(14, 0))

        for variable in (
            self.time_mode_var, self.depart_enabled_var, self.arrive_enabled_var,
            self.depart_at_var, self.arrive_at_var,
            self.depart_tolerance_var, self.arrive_tolerance_var,
            self.depart_from_var, self.depart_to_var,
            self.arrive_from_var, self.arrive_to_var,
        ):
            variable.trace_add("write", self._on_time_preference_changed)
        self._on_time_mode_change()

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
        suffix = "。勾选限定项后即按具体时刻自动筛选并开抢。" if not active else "。只有匹配该时刻范围的车次才会进入抢票。"
        self.time_hint_var.set("具体时刻匹配：" + "；".join(parts) + suffix)

    def _build_people_tab(self):
        left = ttk.LabelFrame(self.tab_people, text="席别优先级（从上到下依次优先）", padding=12)
        left.pack(side="left", fill="both", expand=False, padx=(0, 7))
        right = ttk.LabelFrame(self.tab_people, text="乘车人与票种（逐人自主选择）", padding=12)
        right.pack(side="left", fill="both", expand=True, padx=(7, 0))

        self.seat_listbox = tk.Listbox(
            left, height=11, width=21, exportselection=False, activestyle="none",
            font=("Microsoft YaHei UI", 11), selectbackground="#bfdbfe",
            selectforeground="#0f172a", relief="flat", highlightthickness=1,
            highlightbackground="#cbd5e1",
        )
        self.seat_listbox.pack(fill="both", expand=True)
        add_row = ttk.Frame(left, style="Card.TFrame")
        add_row.pack(fill="x", pady=(8, 4))
        self.add_seat_var = tk.StringVar(value="")
        self.add_seat_box = ttk.Combobox(
            add_row, textvariable=self.add_seat_var, values=SEAT_CHOICES,
            state="readonly", width=11,
        )
        self.add_seat_box.pack(side="left")
        ttk.Button(add_row, text="添加", command=self._add_seat).pack(side="left", padx=(5, 0))
        button_row = ttk.Frame(left, style="Card.TFrame")
        button_row.pack(fill="x", pady=(3, 0))
        ttk.Button(button_row, text="上移", command=lambda: self._move_seat(-1)).pack(side="left")
        ttk.Button(button_row, text="下移", command=lambda: self._move_seat(1)).pack(side="left", padx=4)
        ttk.Button(button_row, text="移除", command=self._remove_seat).pack(side="left")
        ttk.Label(left, style="Muted.TLabel", wraplength=230, justify="left",
                  text="例如把「二等座」放在「一等座」前，系统会先找二等座；也可从可选票预览直接指定席别。"
                  ).pack(anchor="w", pady=(8, 0))

        ttk.Label(
            right, style="Muted.TLabel",
            text="勾选本次出行人；可为每人分别选择成人票或学生票。先点上方「检查登录并读取联系人」。",
        ).pack(anchor="w", pady=(0, 6))
        holder = ttk.Frame(right, style="Card.TFrame")
        holder.pack(fill="both", expand=True)
        self.contact_canvas = tk.Canvas(
            holder, bg=CARD, highlightthickness=0, height=310,
        )
        scrollbar = ttk.Scrollbar(holder, orient="vertical", command=self.contact_canvas.yview)
        self.contact_canvas.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        self.contact_canvas.pack(side="left", fill="both", expand=True)
        self.contact_inner = ttk.Frame(self.contact_canvas, style="Card.TFrame")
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
        ttk.Label(
            self.tab_log, style="Muted.TLabel",
            text="日志已脱敏并写入 cache/logs/；下单状态由共享状态机持久化。",
        ).pack(anchor="w", pady=(0, 6))
        self.log_box = scrolledtext.ScrolledText(
            self.tab_log, height=18, state="disabled", font=("Consolas", 10),
            wrap="word", relief="flat", bg="#f8fafc", fg="#1e293b",
        )
        self.log_box.pack(fill="both", expand=True)

    def _build_tasks_tab(self):
        ttk.Label(
            self.tab_tasks, style="Muted.TLabel",
            text="本次运行各账号的实时状态；可选中一行停止该账号，已停止/成功/待核对等记录会保留供查看。",
        ).pack(anchor="w", pady=(0, 6))
        bottom = ttk.Frame(self.tab_tasks, style="Card.TFrame")
        bottom.pack(side="bottom", fill="x", pady=(8, 0))
        self.task_summary_var = tk.StringVar(value="尚无运行任务。")
        ttk.Label(
            bottom, textvariable=self.task_summary_var, style="Card.TLabel",
        ).pack(side="left")
        self.stop_job_btn = ttk.Button(
            bottom, text="停止所选账号", style="Danger.TButton",
            command=self.stop_selected_job, state="disabled",
        )
        self.stop_job_btn.pack(side="right")
        holder = ttk.Frame(self.tab_tasks, style="Card.TFrame")
        holder.pack(fill="both", expand=True)
        columns = ("account", "route", "date", "target", "status", "detail", "updated")
        self.task_tree = ttk.Treeview(
            holder, columns=columns, show="headings", selectmode="browse", height=16,
        )
        specs = (
            ("account", "账号", 110, "w"),
            ("route", "行程", 180, "w"),
            ("date", "乘车日期", 95, "center"),
            ("target", "车次 / 席别", 150, "w"),
            ("status", "当前状态", 95, "center"),
            ("detail", "最近信息", 280, "w"),
            ("updated", "更新时间", 75, "center"),
        )
        for key, title, width, anchor in specs:
            self.task_tree.heading(key, text=title)
            self.task_tree.column(key, width=width, minwidth=60, anchor=anchor, stretch=(key == "detail"))
        scrollbar = ttk.Scrollbar(holder, orient="vertical", command=self.task_tree.yview)
        self.task_tree.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        self.task_tree.pack(side="left", fill="both", expand=True)

    def _contact_wheel(self, event):
        delta = -1 if event.delta > 0 else 1
        self.contact_canvas.yview_scroll(delta * 3, "units")

    # ---------------- 席位、联系人渲染 ----------------

    def _render_seat_list(self):
        self.seat_listbox.delete(0, "end")
        for index, seat in enumerate(self.selected_seats, 1):
            self.seat_listbox.insert("end", "%d. %s" % (index, seat))

    def _add_seat(self):
        seat = self.add_seat_var.get()
        if not seat:
            return
        if seat in self.selected_seats:
            self.state_var.set("该席别已在优先级列表中")
            return
        self.selected_seats.append(seat)
        self._render_seat_list()
        self.add_seat_var.set("")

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
        for child in self.contact_inner.winfo_children():
            child.destroy()
        if names is None:
            names = list(self.contact_vars)
        if not names:
            ttk.Label(
                self.contact_inner, style="Muted.TLabel",
                text="尚未加载联系人。请先在上方检查登录，登录有效账号的联系人会显示在这里。",
            ).grid(row=0, column=0, sticky="w", pady=8)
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
            item = ttk.Frame(self.contact_inner, style="Card.TFrame")
            item.grid(row=row, column=0, sticky="ew", pady=3, padx=2)
            ttk.Checkbutton(item, text=name, variable=selected).pack(side="left")
            ttk.Label(item, text="票种", style="Card.TLabel").pack(side="right", padx=(6, 4))
            ttk.Combobox(
                item, textvariable=type_var, values=TICKET_OPTIONS,
                state="readonly", width=13,
            ).pack(side="right")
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

    def _render_accounts(self):
        for child in self.account_inner.winfo_children():
            child.destroy()
        self.account_btns = {}
        if not self.accounts:
            ttk.Label(
                self.account_inner, style="Muted.TLabel",
                text="还没有账号，点击左侧「扫码登录 / 刷新账号」添加。",
            ).pack(side="left")
            return
        for name, _ in self.accounts:
            status = self.account_status.get(name, "未检查")
            var = self.account_vars.setdefault(name, tk.BooleanVar(value=True))
            row = ttk.Frame(self.account_inner, style="Card.TFrame")
            row.pack(fill="x", pady=2)
            btn = ttk.Checkbutton(
                row, text="%s  [%s]" % (name, status), variable=var
            )
            btn.pack(side="left")
            self.account_btns[name] = btn
            bound = self.account_targets.get(name)
            if bound is not None:
                ttk.Label(
                    row, text="→ 独立行程：" + _target_binding_summary(bound),
                    style="Card.TLabel",
                ).pack(side="left", padx=(12, 0))
                ttk.Button(
                    row, text="载入", width=4,
                    command=lambda account=name: self.load_account_target(account),
                ).pack(side="right", padx=(3, 0))
                ttk.Button(
                    row, text="解除绑定",
                    command=lambda account=name: self.unbind_account_target(account),
                ).pack(side="right", padx=(3, 0))
                ttk.Button(
                    row, text="重新绑定当前",
                    command=lambda account=name: self.bind_current_target(account),
                ).pack(side="right", padx=(3, 0))
            else:
                ttk.Label(
                    row, text="→ 使用主界面行程（未单独绑定）",
                    style="Muted.TLabel",
                ).pack(side="left", padx=(12, 0))
                ttk.Button(
                    row, text="绑定当前行程",
                    command=lambda account=name: self.bind_current_target(account),
                ).pack(side="right")

    # ---------------- 事件泵 ----------------

    def _drain_events(self):
        if self._shutdown_done:
            return
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "log":
                    self._append_log(payload)
                elif kind == "contacts":
                    self._render_contacts(payload)
                elif kind == "login_check_done":
                    self._on_login_check_done(payload)
                elif kind == "task_status":
                    self._on_task_status(payload)
                elif kind == "preview_done":
                    self._on_preview_done(payload)
                elif kind == "job_result":
                    self._on_job_result(*payload)
        except queue.Empty:
            pass
        self.after(120, self._drain_events)

    def _append_log(self, line: str):
        self.log_box.configure(state="normal")
        self.log_box.insert("end", line + "\n")
        self.log_box.see("end")
        self.log_box.configure(state="disabled")

    def log(self, message: str, account: str = ""):
        self._log.info(message, extra={"account": account_prefix(account)})

    # ---------------- 扫码与登录检查 ----------------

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
        self._checking_login = True
        self._update_controls()
        self.state_var.set("正在检查账号登录态与联系人 ...")
        self.log("开始检查 %d 个账号的登录态 ..." % len(self.account_cookies))
        accounts = list(self.account_cookies.items())
        threading.Thread(
            target=self._check_login_worker, args=(accounts,),
            name="ticket-login-check", daemon=True,
        ).start()

    def _check_login_worker(self, accounts):
        statuses: dict[str, str] = {}
        names_union: list[str] = []
        ok = 0
        for name, cookie in accounts:
            try:
                logged, names = verify_cookie(cookie)
            except AuthExpired:
                logged, names = False, []
            except Exception as exc:
                self.log("检查失败：%s" % redact_text(exc), account=name)
                statuses[name] = "检查失败"
                continue
            statuses[name] = "有效" if logged else "失效"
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
        valid_names = {name for name, status in statuses.items() if status == "有效"}
        archived = []
        try:
            archived = quarantine_duplicate_accounts(valid_names)
        except Exception as exc:
            self.log("整理重复本地账号失败：%s" % redact_text(exc))
        for duplicate_name, kept_name, backup_dir in archived:
            old_status = statuses.pop(duplicate_name, None)
            if old_status == "有效":
                ok = max(0, ok - 1)
            self.log(
                "发现同一个 12306 账号被保存了多次：保留「%s」，重复本地账号「%s」已移入备份 %s"
                % (kept_name, duplicate_name, backup_dir)
            )
        self.events.put((
            "login_check_done",
            (statuses, names_union, ok, len(statuses), len(archived)),
        ))

    def _on_login_check_done(self, payload):
        statuses, names_union, ok, total = payload[:4]
        archived_count = payload[4] if len(payload) > 4 else 0
        self.refresh_accounts()
        self.account_status.update(statuses)
        self._render_accounts()
        self._render_contacts(names_union)
        self.login_var.set("登录态：%d/%d 个账号有效" % (ok, total))
        if archived_count:
            self.state_var.set(
                "登录检查完成；已归档 %d 个重复本地账号，可在「席别优先级与乘车人」中逐人选择票种"
                % archived_count
            )
        else:
            self.state_var.set("登录检查完成，可在「席别优先级与乘车人」中逐人选择票种")
        self._checking_login = False
        self._update_controls()
        if self._close_when_done and not self._running:
            self._shutdown()

    # ---------------- 选票偏好 ----------------

    def _collect(self, mode: str):
        return _build_target(self._preference_snapshot(), self.stations, mode)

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
        target, _ = _build_target(snapshot, self.stations, mode)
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
            _build_target(snapshot, self.stations, MODE_BUY)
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
            messagebox.showwarning("没有账号", "至少勾选一个账号用于开售抢票", parent=self)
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
            messagebox.showwarning("没有账号", "至少勾选一个账号用于查询余票", parent=self)
            return
        self._save_preferences()
        self._previewing = True
        self._update_controls()
        self.state_var.set("正在按当前选票条件查询可选票 ...")
        account, cookie = chosen[0]
        self.log("使用账号 %s 按主界面当前行程查询可选票（只查询，不会下单）" % account)
        threading.Thread(
            target=self._preview_worker, args=(account, cookie, target),
            name="ticket-preview", daemon=True,
        ).start()

    def _preview_worker(self, account, cookie, target):
        sess = None
        try:
            sess = RailSession(cookie, background_interval=3.0, transaction_interval=0.5)
            sess.bootstrap()
            query_url = discover_query_path(sess)
            tickets, _ = query(
                sess, target.train_date, target.from_code, target.to_code, query_url
            )
            candidates = list_candidates(
                tickets, target.trains, target.seats,
                passenger_count=max(1, len(target.passengers)),
                exclude_trains=target.exclude_trains,
                train_types=target.train_types,
                depart_from=target.depart_from, depart_to=target.depart_to,
                arrive_from=target.arrive_from, arrive_to=target.arrive_to,
                sort_by=target.sort_by,
            )
            self.events.put(("preview_done", (candidates, None, target)))
        except AuthExpired as exc:
            self.events.put(("preview_done", (None, "登录态失效：" + redact_text(exc), target)))
        except Exception as exc:
            self.events.put(("preview_done", (None, "查询失败：" + redact_text(exc), target)))
        finally:
            if sess is not None:
                sess.close()

    def _on_preview_done(self, payload):
        candidates, error, target = payload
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
            self.state_var.set("当前条件下暂无满足乘车人数的可购余票")
            messagebox.showinfo(
                "暂无符合条件的票",
                "可按提示放宽时间、车次类型、席别或人数条件后再查询；也可以直接开始监控等待余票。",
                parent=self,
            )
            return
        self.state_var.set("找到 %d 个可购组合，请选择你需要的票" % len(candidates))
        if self._preview_dialog is not None:
            self._preview_dialog.destroy()
        self._preview_dialog = PreviewDialog(self, candidates, target)

    def apply_candidate(self, ticket: dict, seat: str):
        code = str(ticket.get("train_code") or "").upper()
        if not code:
            return
        self.trains_var.set(code)
        excluded = [item for item in _split_train_codes(self.exclude_var.get()) if item != code]
        self.exclude_var.set(",".join(excluded))
        if seat in SEAT_CHOICES:
            self.selected_seats = [seat] + [s for s in self.selected_seats if s != seat]
        type_code = train_type_key(code)
        if type_code in self.train_type_vars:
            self.train_type_vars[type_code].set(True)
        self._render_seat_list()
        self._save_preferences()
        self.state_var.set("已应用所选票：%s %s（优先车次与席别已更新）" % (code, seat))
        self.log("已应用所选票：%s %s；点「开始抢票」后优先按此车次席别匹配" % (code, seat))
        bound = [name for name, _ in self._chosen_accounts() if name in self.account_targets]
        if bound:
            self.log(
                "提示：账号 %s 使用各自绑定的行程，本次应用只更新主界面与未绑定账号；"
                "需更新绑定账号时请先「载入」其行程，修改后再点「重新绑定当前」"
                % "、".join(bound)
            )

    # ---------------- 启动与停止任务 ----------------

    def start(self, mode: str):
        if self._is_busy():
            self.log("当前有任务、预览或登录检查在进行，请稍候")
            return
        if self._competition is not None and self._competition.is_alive():
            self.log("已有任务在运行，请先停止")
            return
        chosen = self._chosen_accounts()
        if not chosen:
            messagebox.showwarning("没有账号", "至少勾选一个账号", parent=self)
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
        for name, cookie in chosen:
            try:
                target = self._build_target_for_account(name, mode, base_snapshot)
            except ValueError as exc:
                messagebox.showwarning(
                    "账号行程需调整", "账号「%s」：%s" % (name, exc), parent=self
                )
                return
            jobs.append(RunnerJob(name, cookie, target, mode))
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
                "%s运行中：%s → %s" % (label, only.from_station, only.to_station)
            )
        else:
            self.state_var.set(
                "%s运行中：%d 个账号，%d 个独立行程（按行程分别停止）"
                % (label, len(jobs), len(unique_targets))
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
        try:
            self.notebook.select(self.tab_tasks)
        except tk.TclError:
            pass
        if mode == MODE_SALE:
            self.after(200, self._tick_sale_status)

    def _reset_task_rows(self, jobs):
        for item in self.task_tree.get_children():
            self.task_tree.delete(item)
        self.task_rows = {}
        self.job_by_id = {}
        for job in jobs:
            target = job.target
            route = "%s→%s" % (target.from_station, target.to_station)
            trains = ",".join(target.trains) if target.trains else "车次按排序"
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
        targets = len({job.target for job in self.job_by_id.values()})
        detail = "；".join("%s %d" % item for item in counts.items())
        prefix = "本次运行已结束" if final else "本次运行"
        self.task_summary_var.set(
            "%s：%d 个账号，%d 个行程%s"
            % (prefix, len(self.task_rows), targets, ("｜" + detail) if detail else "")
        )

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
            self.task_tree.item(job_id, values=values)
            self.task_tree.see(job_id)
        self._refresh_task_summary(final=False)

    def stop_selected_job(self):
        if not self._running or self._competition is None:
            return
        selection = self.task_tree.selection()
        if not selection:
            messagebox.showinfo("停止所选账号", "请先在任务状态表中选择一个账号。", parent=self)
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

    def _on_job_result(self, job, outcome):
        self._outcomes.append((job, outcome))
        self._remaining = max(0, self._remaining - 1)
        if outcome.kind == OUTCOME_AUTH:
            self.account_status[job.account_name] = "失效"
            self._render_accounts()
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
                    "已锁定 %d 个订单（30 分钟内支付）；另有 %d 个订单待核对"
                    % (len(ordered), len(uncertain))
                )
            else:
                self.state_var.set("已锁定 %d 个订单（30 分钟内支付）" % len(ordered))
            extra = ""
            if uncertain:
                extra = (
                    "\n\n另有账号订单结果待核对：\n%s\n请先到 12306 核对未完成订单；"
                    "确认后可用命令行 main.py --resolve-run ID 解除阻断。" % uncertain_details
                )
            messagebox.showinfo(
                "抢票成功",
                "%s\n\n请在 30 分钟内到 12306 App/网页完成支付。\n不付款请尽快取消订单。"
                % "\n".join(lines) + extra,
                parent=self,
            )
        elif uncertain:
            self.state_var.set("订单结果待核对，已停止自动重试")
            messagebox.showwarning(
                "订单结果待核对",
                uncertain_details + "\n\n请先到 12306 核对未完成订单。确认后可用命令行解除阻断：\n"
                "main.py --resolve-run ID --outcome no-order\n"
                "或 main.py --resolve-run ID --outcome ordered --order-id 订单号",
                parent=self,
            )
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
        if self._close_when_done:
            self._shutdown()

    def stop(self):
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
            self.qr_btn, self.login_btn, self.manage_btn, self.watch_btn, self.buy_btn,
            self.sale_btn, self.preview_btn,
        ):
            button.configure(state=normal_or_disabled)
        self.stop_btn.configure(
            state="normal" if (self._running and not self._stop_requested) else "disabled"
        )
        if hasattr(self, "stop_job_btn"):
            self.stop_job_btn.configure(state="normal" if self._running else "disabled")

    def _on_close(self):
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
        default_sale_date = travel_date - datetime.timedelta(days=int(cfg["presale_days"]))
        self.sale_date_var = tk.StringVar(value=default_sale_date.strftime("%Y-%m-%d"))
        self.lead_var = tk.StringVar(value="%g" % float(cfg["sale_lead_seconds"]))
        self.window_var = tk.StringVar(value="%g" % float(cfg["sale_window_seconds"]))
        self.interval_var = tk.StringVar(value="%g" % float(cfg["sale_interval"]))

        header = tk.Frame(self, bg=NAVY, height=62)
        header.pack(fill="x")
        header.pack_propagate(False)
        tk.Label(
            header, text="开售模式 · 让工具替你守到开售那一刻",
            bg=NAVY, fg="white", font=("Microsoft YaHei UI", 14, "bold"),
        ).pack(side="left", padx=18, pady=14)

        card = ttk.Frame(self, style="Card.TFrame", padding=18)
        card.pack(fill="both", expand=True, padx=14, pady=12)
        ttk.Label(
            card, style="Card.TLabel",
            text="目标行程：%s → %s   %s   共 %d 位乘车人" % (
                target.from_station, target.to_station,
                target.train_date, len(target.passengers),
            ),
            font=("Microsoft YaHei UI", 11, "bold"),
        ).grid(row=0, column=0, columnspan=5, sticky="w", pady=(0, 12))

        ttk.Label(card, text="出发站起售时间", style="Card.TLabel").grid(
            row=1, column=0, sticky="w", pady=6
        )
        self.sale_time_picker = TimePicker(card, self.sale_time_var)
        self.sale_time_picker.grid(row=1, column=1, sticky="w", padx=(10, 8), pady=6)
        ttk.Label(card, text="（例如北京南 12:45，以 12306 公布为准）", style="Muted.TLabel").grid(
            row=1, column=2, columnspan=2, sticky="w", pady=6
        )
        ttk.Button(
            card, text="12306 起售时间查询",
            command=lambda: webbrowser.open("https://www.12306.cn/index/view/infos/sale_time.html"),
        ).grid(row=1, column=4, sticky="e", padx=(8, 0), pady=6)

        ttk.Label(card, text="开售日期", style="Card.TLabel").grid(
            row=2, column=0, sticky="w", pady=6
        )
        ttk.Entry(card, textvariable=self.sale_date_var, width=14).grid(
            row=2, column=1, sticky="w", padx=(10, 8), pady=6
        )
        ttk.Label(card, text="提前", style="Card.TLabel").grid(row=2, column=2, sticky="e", pady=6)
        ttk.Spinbox(card, from_=1, to=60, textvariable=self.presale_days_var, width=5).grid(
            row=2, column=3, sticky="w", padx=4, pady=6
        )
        ttk.Label(card, text="天", style="Card.TLabel").grid(row=2, column=4, sticky="w", pady=6)

        ttk.Button(
            card, text="按乘车日期提前天数重算",
            command=self._recalculate_date,
        ).grid(row=3, column=1, columnspan=2, sticky="w", padx=(10, 0), pady=(0, 8))
        ttk.Label(
            card, style="Muted.TLabel", wraplength=430, justify="left",
            text="默认开售日期 = 乘车日期 − 提前天数；预售期按官方口径可能相差一天，请直接修改上面的日期。",
        ).grid(row=3, column=2, columnspan=3, sticky="w", pady=(0, 8))

        timing = ttk.LabelFrame(card, text="待命与冲刺节奏（秒）", padding=10)
        timing.grid(row=4, column=0, columnspan=5, sticky="ew", pady=(4, 10))
        ttk.Label(timing, text="开售前提前", style="Card.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Spinbox(timing, from_=0, to=600, textvariable=self.lead_var, width=7).grid(
            row=0, column=1, padx=(5, 12)
        )
        ttk.Label(timing, text="秒开始查票；开售冲刺", style="Card.TLabel").grid(row=0, column=2, sticky="w")
        ttk.Spinbox(timing, from_=10, to=1800, textvariable=self.window_var, width=7).grid(
            row=0, column=3, padx=(5, 12)
        )
        ttk.Label(timing, text="秒；冲刺查票间隔", style="Card.TLabel").grid(row=0, column=4, sticky="w")
        ttk.Spinbox(timing, from_=3, to=30, increment=0.5,
                    textvariable=self.interval_var, width=6).grid(row=0, column=5, padx=(5, 0))
        ttk.Label(timing, text="秒（最低 3 秒，遇限流自动退避）", style="Muted.TLabel").grid(
            row=1, column=0, columnspan=6, sticky="w", pady=(6, 0)
        )

        self.plan_var = tk.StringVar(value="")
        ttk.Label(
            card, textvariable=self.plan_var, style="Card.TLabel",
            wraplength=690, justify="left", font=("Microsoft YaHei UI", 10, "bold"),
        ).grid(row=5, column=0, columnspan=5, sticky="w", pady=(2, 6))
        ttk.Label(
            card, style="Muted.TLabel", wraplength=690, justify="left",
            text="提示：开售前请保持电脑唤醒、网络稳定、登录有效。到点后自动轮询并直接下单；"
                 "遇到 429/403 会退避，不绕过验证码或风控。冲刺结束后继续常规监控捡漏。",
        ).grid(row=6, column=0, columnspan=5, sticky="w", pady=(0, 8))

        actions = ttk.Frame(card, style="Card.TFrame")
        actions.grid(row=7, column=0, columnspan=5, sticky="ew", pady=(6, 0))
        ttk.Button(actions, text="取消", command=self.destroy).pack(side="right")
        ttk.Button(
            actions, text="开始开售抢票", style="Sale.TButton", command=self._start,
        ).pack(side="right", padx=(0, 8))

        for variable in (
            self.sale_time_var, self.presale_days_var, self.sale_date_var,
            self.lead_var, self.window_var, self.interval_var,
        ):
            variable.trace_add("write", self._update_plan)
        self.bind("<Escape>", lambda event: self.destroy())
        self._update_plan()
        self.update_idletasks()
        try:
            x = app.winfo_rootx() + max(20, (app.winfo_width() - 980) // 2)
            y = app.winfo_rooty() + max(20, (app.winfo_height() - 690) // 2)
            self.geometry("980x690+%d+%d" % (max(0, x), max(0, y)))
        except tk.TclError:
            pass
        self.grab_set()

    def _recalculate_date(self):
        try:
            days = int(self.presale_days_var.get())
            if not (1 <= days <= 60):
                raise ValueError
            travel = datetime.datetime.strptime(self.target.train_date, "%Y-%m-%d").date()
            self.sale_date_var.set((travel - datetime.timedelta(days=days)).strftime("%Y-%m-%d"))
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
            return
        epoch = sale_dt.timestamp()
        wake = format_china_time(epoch - lead, "%H:%M:%S")
        end = format_china_time(epoch + window, "%H:%M:%S")
        prefix = ""
        if epoch < time.time():
            prefix = "注意：该开售时间已过，将直接进入冲刺窗口或常规监控。\n"
        self.plan_var.set(
            "%s计划：%s %s 开售；%s 开始待命查票，开售后冲刺 %g 秒（约至 %s），"
            "冲刺间隔 %g 秒，之后继续常规监控捡漏。\n默认按乘车日期提前 %d 天估算开售日期。"
            % (
                prefix, date_text, sale_time, wake, window, end, interval, days,
            )
        )

    def _start(self):
        try:
            sale_dt, date_text, sale_time, lead, window, interval, days = self._parse_timing()
        except (ValueError, TypeError) as exc:
            messagebox.showwarning("开售模式配置需调整", str(exc), parent=self)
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
    """实时可选票列表：点选具体车次+席别并应用到抢票偏好。"""

    def __init__(self, app: App, candidates, target: TripTarget):
        super().__init__(app)
        self.app = app
        self.candidates = list(candidates)
        self.target = target
        self.title("可选票预览 · 选择你需要的票")
        self.geometry("900x500")
        self.minsize(760, 420)
        self.configure(bg=BG)
        self.transient(app)
        header = tk.Frame(self, bg=NAVY, height=60)
        header.pack(fill="x")
        header.pack_propagate(False)
        tk.Label(
            header, text="%s → %s  %s" % (
                target.from_station, target.to_station, target.train_date
            ),
            bg=NAVY, fg="white", font=("Microsoft YaHei UI", 13, "bold"),
        ).pack(side="left", padx=16, pady=12)
        tk.Label(
            header, text="共 %d 个可购组合 · 双击或选中后应用" % len(self.candidates),
            bg=NAVY, fg="#dbeafe", font=("Microsoft YaHei UI", 10),
        ).pack(side="right", padx=16)

        body = ttk.Frame(self, style="Card.TFrame", padding=10)
        body.pack(fill="both", expand=True, padx=12, pady=10)
        columns = ("train", "depart", "arrive", "duration", "type", "seat", "count")
        self.tree = ttk.Treeview(body, columns=columns, show="headings", selectmode="browse")
        headings = {
            "train": ("车次", 100), "depart": ("出发", 90), "arrive": ("到达", 90),
            "duration": ("历时", 90), "type": ("类型", 110),
            "seat": ("席别", 100), "count": ("余票", 100),
        }
        for column, (label, width) in headings.items():
            self.tree.heading(column, text=label)
            self.tree.column(column, width=width, anchor="center")
        ybar = ttk.Scrollbar(body, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=ybar.set)
        ybar.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)
        for index, (ticket, seat) in enumerate(self.candidates):
            count = int(ticket.get("seats", {}).get(seat, 0) or 0)
            self.tree.insert(
                "", "end", iid=str(index), values=(
                    ticket.get("train_code", ""),
                    ticket.get("start_time", ""),
                    ticket.get("arrive_time", ""),
                    ticket.get("duration", ""),
                    TRAIN_TYPE_LABELS.get(train_type_key(ticket.get("train_code", "")), "其他"),
                    seat, "有" if count >= 999 else count,
                ),
            )
        self.tree.bind("<Double-1>", lambda event: self._apply_selected())

        actions = ttk.Frame(self, style="TFrame")
        actions.pack(fill="x", padx=12, pady=(0, 12))
        ttk.Label(
            actions, text="应用后会把该车次设为优先车次，并把所选席别排到第一位。",
            foreground=MUTED,
        ).pack(side="left")
        ttk.Button(actions, text="关闭", command=self.destroy).pack(side="right")
        ttk.Button(
            actions, text="使用所选车次和席别", command=self._apply_selected,
            style="Accent.TButton",
        ).pack(side="right", padx=(0, 8))
        self.protocol("WM_DELETE_WINDOW", self.destroy)
        self.grab_set()

    def _apply_selected(self):
        selection = self.tree.selection()
        if not selection:
            messagebox.showinfo("请选择", "请先在列表中选择一个车次与席别组合。", parent=self)
            return
        ticket, seat = self.candidates[int(selection[0])]
        self.app.apply_candidate(ticket, seat)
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


def main():
    import traceback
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


if __name__ == "__main__":
    main()
