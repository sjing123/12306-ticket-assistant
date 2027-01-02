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
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
import webbrowser
from dataclasses import replace
from tkinter import messagebox, scrolledtext, simpledialog, ttk

from credentials import (
    archive_account, list_accounts, quarantine_duplicate_accounts,
    read_account_identity, safe_account_name, save_account_cookie,
)
from domain import (
    MODE_BUY, MODE_OBSERVE, MODE_SALE, MODE_VALIDATE, MODE_WATCH, OUTCOME_AUTH, OUTCOME_ERROR, OUTCOME_EXHAUSTED,
    OUTCOME_ORDERED, OUTCOME_STOPPED, OUTCOME_UNCERTAIN, OUTCOME_VALIDATED,
    SEAT_CHOICES, STANDARD_SALE_MIN_INTERVAL, SUCCESS_STOP_ALL, SUCCESS_STOP_GROUP,
    SUCCESS_STOP_NONE, SUCCESS_STOP_POLICIES, TICKET_TYPES, TRAIN_SORT_CODES,
    TRAIN_SORT_LABELS, TRAIN_TYPE_CODES, TRAIN_TYPE_LABELS, TURBO_SALE_DEFAULT_INTERVAL,
    TURBO_SALE_MIN_INTERVAL, RunnerJob, RuntimePolicy, TripTarget,
)
from engine import TaskCoordinator
from errors import AccountBindingError, AuthExpired, ConfigError
from background_tasks import (
    BackgroundTaskRegistry, HEARTBEAT_GRACE_MS, account_budget_ms, route_budget_ms,
)
from battle_report import build_battle_report, suggest_relaxations
from close_confirm import ask_close_action
from error_guidance import suggest_next_step
import run_history
from update_check import build_update_message, fetch_latest_version, fetch_release_details
from scenario_store import (
    load_scenarios_report, make_scenario, save_scenarios, scenario_sale_datetime, scenario_sale_key,
)
from tray_support import SystemTray
from passenger_guard import find_startup_conflicts, find_conflicting_jobs
from single_instance import SingleInstanceLock, activate_existing_window, consume_activation_request
from app_helpers import (
    build_experiment_tag, recent_experiment_tags, _valid_clock,
    _format_age_text, _sale_expired_notice, _sale_short_lead_notice,
    sale_mode_banner_text, _exact_window, _split_train_codes,
    _target_binding_summary, _format_wait, CLOCK_RE, SALE_SHORT_LEAD_SECONDS,
)
from login_qr import (
    QrLogin, STATE_EXPIRED, STATE_OK, STATE_SCANNED, resolve_account_identity,
    save_logged_in_account, verify_cookie,
)
from logging_utils import account_prefix, configure_logging, redact_text
from notify import AsyncNotifier, send_all_sync
from query import (
    RouteTicketCollector, candidate_and_waitlist_report, discover_query_path, query,
    train_type_key,
)
from session import RailSession
from settings import (
    parse_notify, read_notify_config, read_station_aliases_config, save_notify_config,
)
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

from app_preferences import (
    LOGIN_KEEPALIVE_INTERVAL_MS, TICKET_OPTIONS, PREF_FILE, STATION_ALIAS_RULES, SORT_LABEL_TO_CODE, TOLERANCE_OPTIONS, TOLERANCE_LABELS,
    SUCCESS_POLICY_LABELS, SUCCESS_POLICY_CODES,
    default_preferences, load_ui_preferences, save_ui_preferences, _build_target,
)

from app_accounts_mixin import AccountMixin
from result_card_dialog import ResultCardDialog
from app_preview_mixin import PreviewMixin
from ui_build_mixin import UiBuildMixin
from profile_config import IS_PUBLIC

HERE = app_dir()
RESOURCE_DIR = resource_dir()
CONFIG_FILE = os.path.join(HERE, "config.yaml")
LOG_DIR = os.path.join(HERE, "cache", "logs")


def _read_app_version() -> str:
    try:
        with open(os.path.join(HERE, "VERSION"), "r", encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


APP_VERSION = _read_app_version()
APP_TITLE = ("12306 选票助手（公开版）" if IS_PUBLIC else "12306 选票助手") + (
    (" v%s" % APP_VERSION) if APP_VERSION else ""
)
APP_TRAY_NAME = "ticket12306_public" if IS_PUBLIC else "ticket12306"
# 登录态保活：应用空闲运行时每 15 分钟一次轻量探活/刷新票据；不改变 12306 服务端的绝对有效期。
# 距开售不足该秒数时提醒：精确校时 + 50 秒预热 + 4.3 秒边界连接预热需要充足提前量。





CARD = SURFACE

































class App(UiBuildMixin, AccountMixin, PreviewMixin, tk.Tk):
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
        self._keepalive_running = False
        self._keepalive_after_id = None
        self._previewing = False
        self._stop_requested = False
        self._close_when_done = False
        self._shutdown_done = False
        self._competition: TaskCoordinator | None = None
        self._outcomes: list = []
        self._announced_order_runs: set = set()
        self._linked_stop_reasons: dict[str, str] = {}
        self.scenarios, migrated_scenarios = load_scenarios_report()
        self._scenarios_migrated_on_load = list(migrated_scenarios)
        if migrated_scenarios:
            try:
                # 一次性写回迁移结果（带 snapshot_version），避免每次启动重复迁移。
                save_scenarios(self.scenarios)
            except OSError:
                pass
        self._scenario_dialog = None
        self._scenario_loaded_for = ""
        self._schedule_logged: set = set()
        self._schedule_tick_id = None
        self._tray = None
        self._force_exit = False
        self._tray_hint_shown = False
        self._tray_exit_requested = False
        self._restart_on_exit = False
        self._update_check_running = False
        self._source_snapshot = None
        self._source_change_notified = False
        self._last_source_check = 0.0
        if not getattr(sys, "frozen", False):
            try:
                import source_watch
                self._source_snapshot = source_watch.snapshot_source_files(HERE)
            except Exception:
                self._source_snapshot = None
        self._remaining = 0
        self._qr_dialog: QrDialog | None = None
        self._account_dialog: AccountManagerDialog | None = None
        self._notify_dialog: NotifySettingsDialog | None = None
        self._preview_dialog: PreviewDialog | None = None
        self._date_dialog: CalendarDialog | None = None

        self._log = configure_logging(
            os.environ.get("TICKET12306_LOG_DIR") or LOG_DIR,
            gui_callback=lambda line: self.events.put(("log", line)),
        )
        self.stations = load_stations()
        self.station_names = sorted({
            name for name in self.stations
            if any("\u4e00" <= ch <= "\u9fff" for ch in name)
        })
        self.journal = OrderJournal()
        self.notifier = AsyncNotifier(
            read_notify_config(CONFIG_FILE),
            timer_store=os.path.join(HERE, "cache", "notify_timers.json"),
        )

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
        self.presale_keepalive_var = tk.BooleanVar(
            value=bool(self.prefs.get("presale_keepalive", not IS_PUBLIC))
        )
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
        self._log_recent: list[str] = []
        self._log_filter_keyword = ""
        self._log_filter_category = "全部"
        self.log_filter_var = tk.StringVar(value="")
        self.log_filter_category_var = tk.StringVar(value="全部")
        self.log_filter_count_var = tk.StringVar(value="")
        self._dock_summary_job = None
        self._time_hint_job = None
        self._station_hint_job = None
        self._login_check_generation = 0
        self._login_check_watchdog = None
        self._keepalive_generation = 0
        self._keepalive_watchdog = None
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
        self._keepalive_budget_seconds = 30.0

        self._configure_styles()
        self.sale_cfg = {
            "sale_date": "",
            "sale_time": self.prefs["sale_time"],
            "presale_days": int(self.prefs["presale_days"]),
            "sale_lead_seconds": float(self.prefs["sale_lead_seconds"]),
            "sale_window_seconds": float(self.prefs["sale_window_seconds"]),
            "post_window_fast_seconds": float(self.prefs.get("post_window_fast_seconds", 0.0) or 0.0),
            "post_window_interval": float(self.prefs.get("post_window_interval", 2.0) or 2.0),
            "turbo_sale": bool(self.prefs.get("turbo_sale", False)),
            "sale_interval": float(self.prefs["sale_interval"]),
        }
        self._sale_dialog: SaleModeDialog | None = None
        self._build_ui()
        self._fit_initial_window()
        self._announce_scenario_migration()
        self.after(120, self._drain_events)
        self.after(400, self.check_login)
        self.after(1000, self._schedule_tick)
        self.after(LOGIN_KEEPALIVE_INTERVAL_MS, self._login_keepalive_tick)
        self.protocol("WM_DELETE_WINDOW", self._on_close)


    # ---------------- 样式与界面 ----------------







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
            variable.trace_add("write", self._schedule_dock_summary)

    def _schedule_dock_summary(self, *_args):
        try:
            if self._dock_summary_job is not None:
                self.after_cancel(self._dock_summary_job)
            self._dock_summary_job = self.after(120, self._update_dock_summary)
        except tk.TclError:
            pass

    def _schedule_time_hint(self, *_args):
        try:
            if self._time_hint_job is not None:
                self.after_cancel(self._time_hint_job)
            self._time_hint_job = self.after(100, self._update_time_hint)
        except tk.TclError:
            pass

    def _schedule_station_hint(self, *_args):
        try:
            if self._station_hint_job is not None:
                self.after_cancel(self._station_hint_job)
            self._station_hint_job = self.after(120, self._update_station_rule_hint)
        except tk.TclError:
            pass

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


    # ---------------- 账号 ----------------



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
        try:
            # 再次双击快捷方式时由新进程 signal，本进程在自己的 Tk 线程恢复窗口。
            if consume_activation_request():
                self._on_tray_action("show")
        except Exception:
            pass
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
                elif kind == "keepalive_done":
                    self._on_keepalive_done(payload)
                elif kind == "update_check_done":
                    self._on_update_check_done(payload)
                elif kind == "notify_test_done":
                    self._on_notify_test_done(payload)
                elif kind == "candidate_checkup_done":
                    self._on_candidate_checkup_done(payload)
                elif kind == "candidate_checkup_progress":
                    self._on_candidate_checkup_progress(payload)
                elif kind == "tray_action":
                    self._on_tray_action(payload)
                elif kind == "task_status":
                    self._on_task_status(payload)
                elif kind == "preview_done":
                    self._on_preview_done(payload)
                elif kind == "preview_progress":
                    self._on_preview_progress(payload)
                elif kind == "job_result":
                    self._on_job_result(*payload)
        except queue.Empty:
            pass
        if log_lines:
            self._append_log_lines(log_lines)

    def _append_log(self, line: str):
        self._append_log_lines([str(line)])

    def _append_log_lines(self, lines):
        lines = [str(line) for line in (lines or []) if line is not None]
        if not lines:
            return
        recent = getattr(self, "_log_recent", None)
        if recent is None:
            recent = []
            self._log_recent = recent
        recent.extend(lines)
        if len(recent) > 2000:
            del recent[:-2000]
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

    def _log_line_visible(self, line: str) -> bool:
        import log_filters
        return log_filters.line_matches(
            line,
            str(getattr(self, "_log_filter_keyword", "") or ""),
            str(getattr(self, "_log_filter_category", "全部") or "全部"),
        )

    def _insert_log_lines(self, lines, *, apply_filter: bool = True):
        if not hasattr(self, "log_box"):
            return
        lines = [str(line) for line in (lines or []) if line is not None]
        if apply_filter:
            lines = [line for line in lines if self._log_line_visible(line)]
        if not lines:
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

    def _apply_log_filter(self):
        keyword_var = getattr(self, "log_filter_var", None)
        category_var = getattr(self, "log_filter_category_var", None)
        self._log_filter_keyword = str(
            keyword_var.get() if keyword_var is not None else ""
        ).strip()
        self._log_filter_category = str(
            category_var.get() if category_var is not None else "全部"
        ).strip() or "全部"
        self._reload_log_view()

    def _clear_log_filter(self):
        keyword_var = getattr(self, "log_filter_var", None)
        category_var = getattr(self, "log_filter_category_var", None)
        try:
            if keyword_var is not None:
                keyword_var.set("")
            if category_var is not None:
                category_var.set("全部")
        except tk.TclError:
            pass
        self._apply_log_filter()

    def _reload_log_view(self):
        """按当前过滤条件把最近日志（内存保留的 _log_recent）重新画到日志框。"""
        if not hasattr(self, "log_box"):
            return
        lines = list(getattr(self, "_log_recent", []) or [])
        visible = [line for line in lines if self._log_line_visible(line)]
        try:
            self.log_box.configure(state="normal")
            self.log_box.delete("1.0", "end")
            self.log_box.configure(state="disabled")
        except tk.TclError:
            return
        self._insert_log_lines(lines, apply_filter=True)
        count_var = getattr(self, "log_filter_count_var", None)
        if count_var is not None:
            try:
                count_var.set("显示 %d / %d 行" % (min(len(visible), 1200), len(lines)))
            except tk.TclError:
                pass

    def _flush_log_buffer(self):
        buffer = getattr(self, "_log_buffer", None)
        if not buffer:
            return
        lines = list(buffer)
        self._log_buffer = []
        self._insert_log_lines(lines)

    def _load_log_file_tail(self, max_lines: int = 600):
        """从磁盘日志加载最近若干行到界面，用于弥补重启/界面缓冲丢失。"""
        import os as _os
        path = _os.path.join(LOG_DIR, "ticket12306.log")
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
        clean_lines = [line.rstrip("\r\n") for line in lines]
        self._log_recent = clean_lines[-1200:]
        self.log_box.configure(state="normal")
        self.log_box.delete("1.0", "end")
        self.log_box.configure(state="disabled")
        self._insert_log_lines(clean_lines)
        self.state_var.set("已从磁盘日志加载最近 %d 行（%s）" % (len(lines), path))

    def _open_log_file(self):
        import os as _os
        path = _os.path.join(LOG_DIR, "ticket12306.log")
        try:
            if hasattr(_os, "startfile"):
                _os.startfile(path)
            else:
                import webbrowser
                webbrowser.open("file://" + path)
        except Exception as exc:
            self.log("打开日志文件失败：%s" % redact_text(str(exc)))

    def _copy_logs(self):
        text = self.log_box.get("1.0", "end-1c")
        self.clipboard_clear()
        self.clipboard_append(text)
        if not self._is_busy():
            self.state_var.set("已复制运行日志到剪贴板")

    def _clear_log_view(self):
        self.log_box.configure(state="normal")
        self.log_box.delete("1.0", "end")
        self.log_box.configure(state="disabled")
        self._log_recent = []
        self._log_buffer = []
        try:
            self.log_filter_count_var.set("")
        except (AttributeError, tk.TclError):
            pass

    def log(self, message: str, account: str = ""):
        self._log.info(message, extra={"account": account_prefix(account)})

    # ---------------- 扫码与登录检查 ----------------








    def _presale_keepalive_enabled(self) -> bool:
        """开售前保活/预检开关：公开版默认关闭，个人版默认开启（由偏好记忆）。"""
        var = self.__dict__.get("presale_keepalive_var")
        if var is not None:
            try:
                return bool(var.get())
            except Exception:
                pass
        return not IS_PUBLIC

    def _on_presale_keepalive_toggle(self) -> None:
        self._save_preferences()
        try:
            if self._keepalive_after_id is not None:
                self.after_cancel(self._keepalive_after_id)
                self._keepalive_after_id = None
        except Exception:
            pass
        enabled = self._presale_keepalive_enabled()
        if enabled:
            self._login_keepalive_tick()
            self.log("已开启开售前保活/预检：空闲时每 15 分钟探活并刷新登录票据")
            self.state_var.set("开售前保活/预检已开启")
        else:
            self.log("已关闭开售前保活/预检：不会后台探活；开售前建议手动点「检查登录」")
            self.state_var.set("开售前保活/预检已关闭")

    def _verify_and_persist_account(self, name: str, cookie: str):
        """探活并在票据刷新时加密保存最新 Cookie；返回 (有效, 联系人, 是否刷新保存)。"""
        try:
            result = verify_cookie(cookie, return_cookie=True)
        except TypeError:
            # 兼容测试/外部注入的旧 verify_cookie（只返回二元组）。
            result = verify_cookie(cookie)
        if len(result) >= 3:
            logged, names, new_cookie = result[0], result[1], result[2]
        else:
            logged, names = result
            new_cookie = cookie
        changed = False
        guard = getattr(self, "_presale_keepalive_enabled", None)
        keepalive_enabled = guard() if callable(guard) else (not IS_PUBLIC)
        if logged and keepalive_enabled and new_cookie and new_cookie != cookie:
            try:
                save_account_cookie(
                    name, new_cookie, identity=read_account_identity(name),
                )
                changed = True
            except Exception as exc:
                self.log(
                    "刷新后的登录票据保存失败：%s" % redact_text(exc), account=name,
                )
        return logged, names, changed



    # ---------------- 登录态保活（空闲时每 15 分钟） ----------------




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
            "presale_keepalive": bool(self.presale_keepalive_var.get()),
            "sale_date": str(self.sale_cfg.get("sale_date", "") or ""),
            "sale_time": self.sale_cfg["sale_time"],
            "presale_days": int(self.sale_cfg["presale_days"]),
            "sale_lead_seconds": float(self.sale_cfg["sale_lead_seconds"]),
            "sale_window_seconds": float(self.sale_cfg["sale_window_seconds"]),
            "post_window_fast_seconds": float(self.sale_cfg.get("post_window_fast_seconds", 0.0) or 0.0),
            "post_window_interval": float(self.sale_cfg.get("post_window_interval", 2.0) or 2.0),
            "turbo_sale": bool(self.sale_cfg.get("turbo_sale", False)),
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
        presale_keepalive = snapshot.get("presale_keepalive")
        if isinstance(presale_keepalive, bool) and hasattr(self, "presale_keepalive_var"):
            self.presale_keepalive_var.set(presale_keepalive)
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
            target = self._build_target_for_account(chosen[0][0], MODE_OBSERVE, base_snapshot)
            for name, _ in chosen[1:]:
                self._build_target_for_account(name, MODE_OBSERVE, base_snapshot)
        except ValueError as exc:
            messagebox.showwarning("开售条件需调整", str(exc), parent=self)
            return
        self._save_preferences()
        self._sale_dialog = SaleModeDialog(self, target)

    # ---------------- 场景方案库 / 预约启动 ----------------

    def _announce_scenario_migration(self):
        """启动时提示旧场景方案已按新默认迁移（极速开售关闭 / 3 秒间隔 / 30 秒窗口）。"""
        names = list(self.__dict__.get("_scenarios_migrated_on_load") or [])
        if not names:
            return
        listed = "、".join("「%s」" % name for name in names)
        self.log(
            "场景方案%s沿用旧版极速默认，已按新默认迁移（极速开售关闭、标准间隔 3 秒、冲刺窗口 30 秒）；"
            "可再次编辑并重新保存。" % listed
        )
        try:
            self.state_var.set("场景方案%s已按新默认迁移，可再次编辑" % listed)
        except tk.TclError:
            pass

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
            "sale_window_seconds": float(snapshot.get("sale_window_seconds", self.sale_cfg.get("sale_window_seconds", 30)) or 30),
            "post_window_fast_seconds": float(snapshot.get("post_window_fast_seconds", self.sale_cfg.get("post_window_fast_seconds", 0.0)) or 0.0),
            "post_window_interval": float(snapshot.get("post_window_interval", self.sale_cfg.get("post_window_interval", 2.0)) or 2.0),
            "turbo_sale": bool(snapshot.get("turbo_sale", self.sale_cfg.get("turbo_sale", False))),
            "sale_interval": float(snapshot.get("sale_interval", self.sale_cfg.get("sale_interval", STANDARD_SALE_MIN_INTERVAL)) or STANDARD_SALE_MIN_INTERVAL),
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
            if record.get("snapshot_migrated"):
                self.log(
                    "方案「%s」已按新默认迁移（极速开售关闭、标准间隔 3 秒、冲刺窗口 30 秒），"
                    "可再次编辑后重新保存。" % name
                )
            hint = "；该方案已按新默认迁移，可再次编辑" if record.get("snapshot_migrated") else ""
            if missing:
                message = (
                    "方案「%s」已载入，但以下乘车人尚未出现在当前联系人列表：%s。"
                    "请先检查登录并读取联系人后再开始。" % (name, "、".join(missing))
                )
                self.log("方案「%s」缺少联系人：%s" % (name, "、".join(missing)))
                self.state_var.set("已载入方案「%s」；部分乘车人尚未加载，请检查登录%s" % (name, hint))
                messagebox.showwarning("部分乘车人尚未加载", message, parent=self)
            else:
                self.state_var.set("已载入方案「%s」，可点击开始或等待预约自动启动%s" % (name, hint))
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
        try:
            self._check_source_updates()
        except Exception:
            pass
        finally:
            if not self.__dict__.get("_shutdown_done"):
                try:
                    self._schedule_tick_id = self.after(1000, self._schedule_tick)
                except tk.TclError:
                    self._schedule_tick_id = None

    def _check_source_updates(self, *, now: float | None = None, force: bool = False) -> bool:
        """检测源码是否在本进程运行期间被修改；变化时只在日志/状态栏/托盘提醒一次。"""
        if getattr(self, "_source_change_notified", False):
            return False
        baseline = getattr(self, "_source_snapshot", None)
        if not baseline:
            return False
        moment = time.monotonic() if now is None else float(now)
        last = float(getattr(self, "_last_source_check", 0.0) or 0.0)
        try:
            import source_watch
            interval = float(source_watch.SOURCE_CHECK_INTERVAL_SECONDS)
        except Exception:
            interval = 20.0
        if not force and moment - last < interval:
            return False
        self._last_source_check = moment
        try:
            import source_watch
            current = source_watch.snapshot_source_files(HERE)
            changed = source_watch.changed_source_files(baseline, current)
        except Exception:
            return False
        if not changed:
            return False
        self._source_change_notified = True
        self.log(
            "检测到源码已更新（%d 个文件）：请从托盘右键「退出并重启更新」后重启，新代码才会生效。"
            % len(changed)
        )
        try:
            self.state_var.set("检测到源码已更新，请从托盘右键「退出并重启更新」后生效")
        except tk.TclError:
            pass
        tray = getattr(self, "_tray", None)
        if tray is not None:
            try:
                tray.notify(
                    "12306 选票助手",
                    "检测到源码已更新，请重启后生效（托盘菜单：退出并重启更新）",
                )
            except Exception:
                pass
        return True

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
            if IS_PUBLIC and record.get("auto_mode") == "observe":
                # 公开版不提供只读观测；旧配置/复制来的方案不能静默改成真实下单。
                self._schedule_log_once(
                    "observe_unsupported:%s" % name,
                    "预约方案「%s」启用了公开版不支持的只读观测模式，已跳过自动启动。" % name,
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
                # 已确认登录失效的账号不再每秒自动重查：否则会不断刷「开始检查/登录态失效」
                # 日志并重复发请求。等用户重新扫码登录（会触发 check_login）后再继续。
                expired = any(
                    self.account_status.get(account) == "失效"
                    for account, _cookie in chosen
                )
                if not expired and not self._checking_login and not self._keepalive_running:
                    self.check_login()
                continue
            mode = MODE_OBSERVE if record.get("auto_mode") == "observe" else MODE_SALE
            self.log(
                "预约启动：方案「%s」开售 %s，提前 %d 分钟自动开始%s"
                % (name, sale_key, lead_minutes, "只读观测" if mode == MODE_OBSERVE else "开售抢票")
            )
            self._skip_preflight_once = True
            try:
                self.start(mode)
            finally:
                self._skip_preflight_once = False
            if self._running and self._competition is not None:
                record["last_triggered_sale_at"] = sale_key
                record["last_triggered_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                self._active_scenario_name = name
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
                    on_restart=lambda: self.events.put(("tray_action", "restart")),
                    on_check_update=lambda: self.events.put(("tray_action", "check_update")),
                    title=APP_TITLE,
                    name=APP_TRAY_NAME,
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
                if self.state() == "iconic":
                    self.state("normal")
                self.update_idletasks()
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
            return
        if action == "restart":
            self._request_restart()
            return
        if action == "check_update":
            self._check_update_async()

    def _request_restart(self) -> bool:
        """托盘「退出并重启更新」：优雅关闭当前实例，main() 释放单实例锁后启动新进程。"""
        if self._competition is not None and self._competition.is_alive():
            if self._competition.in_critical_section():
                messagebox.showwarning(
                    "订单处理中", "确认占座或订单核对正在进行，请等待结果明确后再重启。", parent=self,
                )
                return False
            if not messagebox.askyesno("退出并重启", "任务仍在查询阶段，停止并重启程序？", parent=self):
                return False
            self._restart_on_exit = True
            self._close_when_done = True
            self.state_var.set("当前任务停止后自动重启…")
            self.stop()
            return True
        if self._checking_login or self._previewing:
            self._restart_on_exit = True
            self._close_when_done = True
            self.state_var.set("当前检查结束后自动重启…")
            return True
        self._restart_on_exit = True
        self._shutdown()
        return True

    def _check_update_async(self) -> None:
        if self.__dict__.get("_update_check_running"):
            self.state_var.set("正在检查新版本，请稍候…")
            return
        self._update_check_running = True
        self._set_update_button(True)
        self.state_var.set("正在检查新版本…（通常约 1 秒完成）")

        def worker():
            try:
                info = fetch_latest_version(timeout=2.5)
            except Exception:
                info = None
            if isinstance(info, dict) and info.get("tag"):
                try:
                    info.update(fetch_release_details(info["tag"], timeout=2.5))
                except Exception:
                    pass
            self.events.put(("update_check_done", info))

        threading.Thread(target=worker, name="ticket-update-check", daemon=True).start()

    def check_update_now(self) -> None:
        """界面「检查新版本」按钮入口（主窗口/更多菜单都可随时点）。"""
        self._check_update_async()

    def _set_update_button(self, checking: bool) -> None:
        button = self.__dict__.get("update_btn")
        if button is None:
            return
        try:
            button.configure(
                state="disabled" if checking else "normal",
                text="检查中…" if checking else "检查新版本",
            )
        except Exception:
            pass

    def _on_update_check_done(self, info) -> None:
        self._update_check_running = False
        self._set_update_button(False)
        message = build_update_message(info, APP_VERSION, is_public=IS_PUBLIC)
        self.log("检查新版本：" + message.replace("\n", " | "))
        try:
            hidden = self.state() == "withdrawn"
        except Exception:
            hidden = False
        if hidden and self.__dict__.get("_tray") is not None:
            try:
                if self._tray.notify("检查新版本", message):
                    return
            except Exception:
                pass
        if hidden:
            try:
                self.deiconify()
                self.lift()
            except tk.TclError:
                pass
        messagebox.showinfo("检查新版本", message, parent=self)

    def copy_diagnostic_summary(self) -> bool:
        """复制最近几轮脱敏战报摘要到剪贴板（无账号/乘车人/Cookie/订单号）。"""
        try:
            text = run_history.build_diagnostic_summary()
            entries = run_history.load_history()
            self.clipboard_clear()
            self.clipboard_append(text)
            self.update_idletasks()
            self.state_var.set("已复制脱敏诊断摘要（最近 %d 条运行记录）" % len(entries))
            self.log("已复制脱敏诊断摘要：最近 %d 条运行记录（不含账号/乘车人/Cookie/订单号）" % len(entries))
            return True
        except Exception as exc:
            self.log("复制诊断摘要失败：%s" % redact_text(str(exc)))
            return False

    # ---------------- 可选票预览 ----------------



    # ---------------- 启动与停止任务 ----------------

    def _contact_problem_for_job(self, job):
        """只检查一个账号；返回 None 表示该账号可自动下单。"""
        if job.mode in (MODE_WATCH, MODE_OBSERVE):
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
        experiment_tag = " ".join(
            str(self.__dict__.get("_pending_experiment_tag", "") or "").split()
        )[:60]
        try:
            self._pending_experiment_tag = ""
        except Exception:
            pass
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
            jobs.append(RunnerJob(name, cookie, target, mode, experiment_tag=experiment_tag))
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
        if mode in (MODE_SALE, MODE_OBSERVE) and not self.__dict__.get("_skip_preflight_once", False):
            try:
                import preflight
                from server_clock import get_last_clock_sync
                checklist = preflight.build_preflight_checklist(
                    chosen=[name for name, _cookie in chosen],
                    account_status=self.account_status,
                    jobs=jobs,
                    sale_cfg=dict(self.sale_cfg),
                    interval=interval,
                    now=time.time(),
                    last_sync=get_last_clock_sync(),
                    skipped=list(skipped_problems or []),
                )
                if not preflight.confirm_preflight(self, checklist):
                    self.state_var.set("未启动：已取消开抢前条件检查清单；请调整后重试")
                    self.log("用户取消开抢前条件检查清单，未启动")
                    return
            except Exception as exc:
                self.log("开抢前检查清单弹出失败（已跳过，不影响启动）：%s" % redact_text(str(exc)))
        self._save_preferences()
        policy_overrides = {}
        if mode in (MODE_SALE, MODE_OBSERVE):
            policy_overrides = {
                "sale_interval": float(self.sale_cfg["sale_interval"]),
                "sale_lead_seconds": float(self.sale_cfg["sale_lead_seconds"]),
                "sale_window_seconds": float(self.sale_cfg["sale_window_seconds"]),
                "post_window_fast_seconds": float(self.sale_cfg.get("post_window_fast_seconds", 0.0) or 0.0),
                "post_window_interval": float(self.sale_cfg.get("post_window_interval", 2.0) or 2.0),
                "turbo_sale": bool(self.sale_cfg.get("turbo_sale", False)),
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
        label = (
            "监控" if mode == MODE_WATCH
            else ("只读观测" if mode == MODE_OBSERVE
                  else ("开售抢票" if mode == MODE_SALE else "抢票"))
        )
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
        if mode in (MODE_SALE, MODE_OBSERVE):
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
        raw_detail = str(detail or "")
        row["detail"] = raw_detail
        row["guidance"] = suggest_next_step(raw_detail)
        current = self.task_tree.item(job_id, "values")
        if current:
            values = list(current)
            while len(values) < 7:
                values.append("")
            values[4] = row["status"]
            values[5] = (row.get("guidance") or row["detail"])[:180]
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
        notifier_obj = self.__dict__.get("notifier")
        notify_enabled = bool(
            getattr(getattr(notifier_obj, "config", None), "enabled", False)
        )
        if not notify_enabled:
            try:
                self.log(
                    "提示：尚未配置手机通知渠道，本次只有电脑弹窗；请点右上角「通知设置」配置 Bark / Server酱 / 企业微信。"
                )
            except Exception:
                pass
        extra = "" if notify_enabled else "\n\n⚠ 尚未配置手机通知渠道，手机不会收到推送；请点右上角「通知设置」配置。"
        messagebox.showinfo(
            "抢票成功",
            "账号「%s」已抢到票，订单号：%s%s\n\n"
            "请在 30 分钟内到 12306 App/网页完成支付。\n不付款请尽快取消订单。%s"
            % (job.account_name, order_ids, tail, extra),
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
        else:
            tip = suggest_next_step(
                str(getattr(outcome, "message", "") or ""), str(getattr(outcome, "kind", "") or ""),
                mode=str(getattr(job, "mode", "") or ""),
            )
            if tip:
                self.state_var.set(tip)
        if self._remaining == 0:
            self._finish_run()

    def _tick_sale_status(self):
        if not self._running or self._run_mode not in (MODE_SALE, MODE_OBSERVE) or self._stop_requested:
            return
        try:
            observe_only = (self._run_mode == MODE_OBSERVE)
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
                if observe_only:
                    text = "%s：已开售 %s，正在只读观测（不下单）" % (
                        "极速观测中" if self.sale_cfg.get("turbo_sale", False) else "只读观测中",
                        _format_wait(-remaining),
                    )
                else:
                    text = "%s：已开售 %s，正在自动抢票" % (
                        "极速开售冲刺中" if self.sale_cfg.get("turbo_sale", False) else "开售冲刺中",
                        _format_wait(-remaining),
                    )
            else:
                text = "开售冲刺已结束：正在常规监控继续捡漏"
            self.state_var.set(text)
        except (ValueError, TypeError, KeyError):
            pass
        self.after(1000, self._tick_sale_status)

    def _finish_run(self):
        stop_requested = self._stop_requested
        outcomes = [outcome for _, outcome in self._outcomes]
        self._record_scenario_run_result(outcomes)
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
        observed = [outcome for outcome in outcomes if int(getattr(outcome, "observed_hits", 0) or 0) > 0]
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
        elif observed:
            self.state_var.set(
                "只读观测命中 %d 次（未下单）：%s"
                % (
                    sum(int(getattr(o, "observed_hits", 0) or 0) for o in observed),
                    "、".join(
                        "%s %s" % (getattr(o, "observed_train", "") or "见日志", getattr(o, "observed_seat", ""))
                        for o in observed
                    ),
                )
            )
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

    def _record_scenario_run_result(self, outcomes):
        """预约方案自动触发的一轮结束后，把结果摘要写回方案记录（上次触发结果/时间）。"""
        name = str(self.__dict__.pop("_active_scenario_name", "") or "")
        record = self.scenarios.get(name) if name else None
        if not isinstance(record, dict):
            return
        kinds = [getattr(outcome, "kind", "") for outcome in (outcomes or [])]
        if OUTCOME_ORDERED in kinds:
            result = "已下单"
            message = "；".join(
                "账号 %s：%s" % (
                    getattr(job, "account_name", ""),
                    ", ".join(getattr(outcome, "order_ids", ()) or ()),
                )
                for job, outcome in self._outcomes
                if getattr(outcome, "kind", "") == OUTCOME_ORDERED
            )
        elif OUTCOME_UNCERTAIN in kinds:
            result = "待核对"
            message = "订单结果待核对，请到 12306 核对未完成订单"
        elif OUTCOME_AUTH in kinds:
            result = "登录失效"
            message = "有账号登录失效，请重新扫码登录"
        elif kinds and any(kind == OUTCOME_STOPPED for kind in kinds):
            result = "已停止" if len(set(kinds)) == 1 else "未成功"
            message = "本轮已停止"
        elif OUTCOME_EXHAUSTED in kinds:
            result = "未成功"
            message = "达到监控次数上限"
        elif kinds and all(kind == OUTCOME_ERROR for kind in kinds):
            result = "异常"
            message = "任务异常结束，请查看运行日志"
        else:
            result = "未成功"
            message = "本轮结束，未下单"
        record["last_result_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        record["last_result_outcome"] = result
        record["last_result_message"] = message[:200]
        try:
            save_scenarios(self.scenarios)
        except OSError:
            pass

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
        if "add_seats" in keys and "people" in getattr(self, "_built_pages", set()):
            added = []
            for seat in SEAT_CHOICES:
                if seat not in self.selected_seats:
                    self.selected_seats.append(seat)
                    added.append(seat)
            if added:
                self._render_seat_list()
                changed.append("补充席别：" + "、".join(added))
        elif "add_seats" in keys:
            added = []
            for seat in SEAT_CHOICES:
                if seat not in self.selected_seats:
                    self.selected_seats.append(seat)
                    added.append(seat)
            if added:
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
            # 最小化（任务栏）时点关闭：先把主窗口还原/置前，再弹关闭确认，
            # 避免模态对话框挂在最小化父窗口下不可见、看起来像“点叉没反应”。
            try:
                if self.state() in ("iconic", "withdrawn"):
                    self.deiconify()
                    if self.state() == "iconic":
                        self.state("normal")
                    self.update_idletasks()
                    self.lift()
            except tk.TclError:
                pass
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














def _crash_report(text: str):
    try:
        os.makedirs(os.path.join(HERE, "cache"), exist_ok=True)
        path = os.path.join(HERE, "cache", "app_error.log")
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("[%s]\n%s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), redact_text(text)))
    except Exception:
        pass


# 兼容导出：弹窗/表单控件实现位于 ui_dialogs.py（必须在 main() 执行前完成导入）
from ui_dialogs import (  # noqa: E402,F401
    TimePicker, TimeRangePicker, SaleModeDialog, NotifySettingsDialog,
    PreviewDialog, CalendarDialog, AccountManagerDialog, QrDialog,
)
from scenario_dialog import ScenarioDialog  # noqa: E402,F401


def _spawn_restart():
    """释放单实例锁后启动一个新的程序进程（托盘「退出并重启更新」）。"""
    entry = ""
    try:
        argv0 = os.path.abspath(sys.argv[0]) if sys.argv and sys.argv[0] else ""
        if argv0.lower().endswith((".py", ".pyw")) and os.path.isfile(argv0):
            entry = argv0
    except Exception:
        entry = ""
    if not entry:
        candidate = os.path.join(HERE, "启动抢票.pyw")
        entry = candidate if os.path.isfile(candidate) else os.path.join(HERE, "app.py")
    command = [sys.executable, entry]
    kwargs = {"cwd": HERE, "close_fds": True}
    if sys.platform.startswith("win"):
        kwargs["creationflags"] = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
    else:
        kwargs["start_new_session"] = True
    try:
        subprocess.Popen(command, **kwargs)
        return True
    except Exception:
        return False


def main():
    import traceback
    lock = SingleInstanceLock()
    if not lock.acquire():
        # 已有实例在运行：只唤起原窗口，本进程直接退出，避免两个引擎同时抢票。
        activate_existing_window()
        return
    app = None
    restart = False
    try:
        app = App()
        app.mainloop()
    except Exception:
        tb = traceback.format_exc()
        _crash_report(tb)
        try:
            messagebox.showerror("12306 智能选票助手 - 启动失败", redact_text(tb[-1200:]))
        except Exception:
            pass
        raise
    finally:
        restart = (app is not None and getattr(app, "_restart_on_exit", False) is True)
        lock.release()
    if restart:
        _spawn_restart()


if __name__ == "__main__":
    main()
