# -*- coding: utf-8 -*-
"""Tk 弹窗与表单控件（从 app.py 拆出，保持原有行为与兼容导出）。"""
from __future__ import annotations

import base64
import calendar
import datetime
import queue
import re
import threading
import time
import tkinter as tk
import webbrowser
from tkinter import messagebox, ttk
from typing import TYPE_CHECKING

from app_helpers import (
    _sale_expired_notice, _sale_short_lead_notice, _valid_clock,
    build_experiment_tag, recent_experiment_tags, sale_mode_banner_text,
)
from credentials import archive_account, list_accounts
from domain import (
    MODE_OBSERVE, MODE_SALE, STANDARD_SALE_MIN_INTERVAL, TRAIN_TYPE_LABELS,
    TURBO_SALE_DEFAULT_INTERVAL, TURBO_SALE_MIN_INTERVAL, TripTarget,
)
from engine import (
    REJECTED_TRAIN_COOLDOWN_SECONDS, TURBO_BURST_AFTER, TURBO_BURST_BEFORE,
    TURBO_BURST_CONNECTIONS, TURBO_BURST_STAGGER,
)
from errors import AccountBindingError, ConfigError
from login_qr import (
    QrLogin, STATE_EXPIRED, STATE_OK, STATE_SCANNED, save_logged_in_account,
)
from logging_utils import redact_text
from notify import send_all_sync
from profile_config import IS_PUBLIC
from query import train_type_key
from server_clock import (
    estimate_sale_date, format_china_time, get_last_clock_sync, parse_china_datetime,
)
from settings import parse_notify, save_notify_config
from ui_kit import (
    AMBER_SOFT, BG, BORDER, Card, DialogHeader, GREEN_DARK, GREEN_SOFT, MUTED,
    NAVY, PRIMARY, PRIMARY_DARK, PRIMARY_SOFT, RED_DARK, RED_SOFT, ScrollFrame,
    SURFACE, SURFACE_ALT, TEXT, TEXT_SECONDARY,
)

if TYPE_CHECKING:
    from app import App

CARD = SURFACE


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

class SaleModeDialog(tk.Toplevel):
    """开售模式设置：确定起售时刻后，由后台待命、校时并在开售时自动冲刺。"""

    def __init__(self, app: App, target: TripTarget):
        super().__init__(app)
        self.app = app
        # 公开版不提供只读观测入口（个人版保留）：弹窗、提示与启动都按 profile 收口。
        self.observe_available = not IS_PUBLIC
        self.target = target
        self.title("开售模式 · 预约开抢")
        # 原 760×560 小于内部文字与节奏设置所需宽度，改为更宽松且可自由缩放。
        self.geometry("980x800")
        self.minsize(940, 760)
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
        self.post_window_var = tk.StringVar(
            value="%g" % float(cfg.get("post_window_fast_seconds", 0.0) or 0.0)
        )
        self.turbo_var = tk.BooleanVar(value=bool(cfg.get("turbo_sale", False)))
        self.interval_var = tk.StringVar(value="%g" % float(cfg["sale_interval"]))
        # 只读观测（dry-run）：每次打开弹窗默认关闭，避免原本要买票时误用观测。
        self.observe_var = tk.BooleanVar(value=False)
        # 实验标签：默认自动生成“月日-时分-出发站-席别-模式”，下拉可选最近标签，仍可手动改。
        self._syncing_tag = False
        self._tag_user_edited = False
        self._auto_experiment_tag = ""
        self.experiment_tag_var = tk.StringVar(value="")
        self._auto_experiment_tag = self._auto_tag_candidate()
        self.experiment_tag_var.set(self._auto_experiment_tag)
        # 记住用户最近一次极速模式下的冲刺间隔；切回极速时恢复，避免停留在标准模式的 3 秒下限。
        self._last_turbo_interval = getattr(
            app, "_last_turbo_interval", None,
        ) or ("%g" % TURBO_SALE_DEFAULT_INTERVAL)
        if self.turbo_var.get():
            try:
                if TURBO_SALE_MIN_INTERVAL <= float(self.interval_var.get()) < STANDARD_SALE_MIN_INTERVAL:
                    self._last_turbo_interval = self.interval_var.get()
            except ValueError:
                pass

        DialogHeader(
            self, "开售抢票", "确定起售时间，到点自动查票，开售后继续捡漏",
        ).pack(fill="x")

        card = Card(self, padding=(22, 18))
        card.pack(fill="both", expand=True, padx=16, pady=14)
        # 弹窗内容放进纵向可滚动容器：默认窗口增高到完整显示；屏幕较矮时出现滚动条而不是裁剪底部按钮。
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
            time_col, text="以 12306 公布为准，如北京南 12:45。", bg=SURFACE,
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
            date_col, text="默认含当天：提前 N−1 天，可修改。", bg=SURFACE,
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
            days_col, text="默认 15 天（含当天）。", bg=SURFACE,
            fg=MUTED, font=("Microsoft YaHei UI", 8),
        ).pack(anchor="w", pady=(5, 0))

        timing_head = tk.Frame(body, bg=SURFACE)
        timing_head.pack(fill="x", pady=(18, 6))
        tk.Label(
            timing_head, text="待命与冲刺节奏", bg=SURFACE, fg=TEXT,
            font=("Microsoft YaHei UI", 11, "bold"),
        ).pack(side="left")
        tk.Label(
            timing_head, text="单位：秒；极速模式最低 0.1 秒，标准模式最低 3 秒；遇到限流会自动退避。",
            bg=SURFACE, fg=MUTED, font=("Microsoft YaHei UI", 9),
        ).pack(side="left", padx=(10, 0))

        turbo_row = tk.Frame(body, bg=SURFACE)
        turbo_row.pack(fill="x", pady=(0, 8))
        tk.Checkbutton(
            turbo_row, text="极速开售（无限制模式）", variable=self.turbo_var,
            command=self._on_turbo_toggle, bg=SURFACE, fg=PRIMARY_DARK,
            activebackground=SURFACE, activeforeground=PRIMARY_DARK,
            selectcolor=SURFACE, highlightthickness=0, bd=0,
            font=("Microsoft YaHei UI", 10, "bold"), cursor="hand2",
        ).pack(side="left")
        tk.Label(
            turbo_row,
            text="仅开售窗口生效；单账号严格串行，遇限流/异常自动退避并冷却。",
            bg=SURFACE, fg=MUTED, font=("Microsoft YaHei UI", 8),
        ).pack(side="left", padx=(10, 0))

        if self.observe_available:
            observe_row = tk.Frame(body, bg=SURFACE)
            observe_row.pack(fill="x", pady=(0, 8))
            self.observe_check = tk.Checkbutton(
                observe_row, text="只读观测（dry-run，不下单）", variable=self.observe_var,
                command=self._on_observe_toggle, bg=SURFACE, fg=PRIMARY_DARK,
                activebackground=SURFACE, activeforeground=PRIMARY_DARK,
                selectcolor=SURFACE, highlightthickness=0, bd=0,
                font=("Microsoft YaHei UI", 10, "bold"), cursor="hand2",
            )
            self.observe_check.pack(side="left")
            tk.Label(
                observe_row,
                text="按同样开售节奏查票，命中只记录 would_hit 和状态轨迹；不提交订单、不占座、不消耗退票次数。",
                bg=SURFACE, fg=MUTED, font=("Microsoft YaHei UI", 8),
            ).pack(side="left", padx=(10, 0))

        # 模式高亮条：真实下单用红色警示，只读观测用绿色说明，避免忘勾只读观测。
        self.mode_banner = tk.Label(
            body, text="", bg=RED_SOFT, fg=RED_DARK, anchor="w", justify="left",
            wraplength=850, padx=12, pady=8,
            font=("Microsoft YaHei UI", 10, "bold"),
        )
        self.mode_banner.pack(fill="x", pady=(0, 8))

        tag_row = tk.Frame(body, bg=SURFACE)
        tag_row.pack(fill="x", pady=(0, 8))
        tk.Label(
            tag_row, text="实验标签", bg=SURFACE, fg=TEXT_SECONDARY,
            font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(side="left")
        self.experiment_tag_box = ttk.Combobox(
            tag_row, textvariable=self.experiment_tag_var, width=36,
            values=self._experiment_tag_choices(), state="normal",
            font=("Microsoft YaHei UI", 9),
        )
        self.experiment_tag_box.pack(side="left", padx=(8, 8))
        self.experiment_tag_box.bind(
            "<<ComboboxSelected>>", self._on_experiment_tag_selected,
        )
        self.experiment_tag_box.bind(
            "<KeyRelease>", self._on_experiment_tag_key,
        )
        tk.Label(
            tag_row, text="自动生成（月日-时分-出发站-席别-模式）；点右侧箭头可选最近标签，也可直接修改",
            bg=SURFACE, fg=MUTED, font=("Microsoft YaHei UI", 8),
        ).pack(side="left")

        timing = tk.Frame(body, bg=SURFACE_ALT, highlightbackground=BORDER, highlightthickness=1)
        timing.pack(fill="x")
        timing_inner = tk.Frame(timing, bg=SURFACE_ALT)
        timing_inner.pack(fill="x", padx=14, pady=11)
        for label, variable, low, high, increment, suffix in (
            ("开售前提前查票", self.lead_var, 0, 600, 1, "秒"),
            ("开售冲刺时长", self.window_var, 10, 1800, 1, "秒"),
            ("开售后缓速档（0=关）", self.post_window_var, 0, 600, 10, "秒"),
            (
                "冲刺查票间隔", self.interval_var,
                TURBO_SALE_MIN_INTERVAL if self.turbo_var.get() else STANDARD_SALE_MIN_INTERVAL,
                30, 0.05, "秒",
            ),
        ):
            group = tk.Frame(timing_inner, bg=SURFACE_ALT)
            group.pack(side="left", padx=(0, 28))
            tk.Label(
                group, text=label, bg=SURFACE_ALT, fg=TEXT_SECONDARY,
                font=("Microsoft YaHei UI", 9, "bold"),
            ).pack(anchor="w")
            row = tk.Frame(group, bg=SURFACE_ALT)
            row.pack(anchor="w", pady=(5, 0))
            spin = ttk.Spinbox(
                row, from_=low, to=high, increment=increment,
                textvariable=variable, width=7,
            )
            spin.pack(side="left")
            if variable is self.interval_var:
                self.interval_spin = spin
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
        self.start_btn = ttk.Button(
            actions, text="开始开售抢票", command=self._start, style="Sale.TButton",
        )
        self.start_btn.pack(side="right", padx=(0, 8))

        for variable in (
            self.sale_time_var, self.presale_days_var, self.sale_date_var,
            self.lead_var, self.window_var, self.interval_var, self.turbo_var,
            self.observe_var, self.experiment_tag_var, self.post_window_var,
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
            req_h = max(760, self.winfo_reqheight())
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
            # 不超出屏幕右下角
            x = max(0, min(int(x), max(0, screen_w - win_w)))
            y = max(0, min(int(y), max(0, screen_h - win_h)))
            self.geometry("%dx%d+%d+%d" % (win_w, win_h, x, y))
            self.minsize(min(900, win_w), min(540, win_h))
        except tk.TclError:
            pass

    def _auto_tag_candidate(self) -> str:
        return build_experiment_tag(
            self.target,
            self.sale_date_var.get() if hasattr(self, "sale_date_var") else "",
            self.sale_time_var.get() if hasattr(self, "sale_time_var") else "",
            bool(self.observe_available and self.observe_var.get()) if hasattr(self, "observe_var") else False,
        )

    def _experiment_tag_choices(self) -> list[str]:
        choices: list[str] = []
        base = self._auto_tag_candidate()
        candidates = [base]
        # 常用实验目的后缀，下拉直接选，不必手动打字；仍可直接编辑。
        candidates.extend(base + suffix for suffix in ("-基线", "-窄窗", "-测边界", "-复测"))
        candidates.extend(recent_experiment_tags(20))
        last = " ".join(str(getattr(self.app, "_last_experiment_tag", "") or "").split())[:60]
        if len(last) >= 3:
            candidates.append(last)
        for item in candidates:
            tag = " ".join(str(item or "").split())[:60]
            if tag and tag not in choices:
                choices.append(tag)
        return choices

    def _refresh_experiment_tag(self, *, force: bool = False) -> None:
        if not hasattr(self, "experiment_tag_var"):
            return
        candidate = self._auto_tag_candidate()
        current = " ".join(str(self.experiment_tag_var.get() or "").split())[:60]
        # 只要用户没手动改过，就跟随开售日期/时间/出发站/席别/模式自动更新。
        if force or (not self._tag_user_edited and (not current or current == self._auto_experiment_tag)):
            self._syncing_tag = True
            try:
                if current != candidate:
                    self.experiment_tag_var.set(candidate)
                self._tag_user_edited = False
            finally:
                self._syncing_tag = False
        self._auto_experiment_tag = candidate
        if hasattr(self, "experiment_tag_box"):
            self.experiment_tag_box.configure(values=self._experiment_tag_choices())

    def _on_experiment_tag_selected(self, _event=None) -> None:
        current = " ".join(str(self.experiment_tag_var.get() or "").split())[:60]
        self._tag_user_edited = bool(current and current != self._auto_experiment_tag)
        self._update_plan()

    def _on_experiment_tag_key(self, _event=None) -> None:
        # 用户手动输入/清空后，不再被自动候选覆盖。
        self._tag_user_edited = True

    def _on_turbo_toggle(self):
        turbo = bool(self.turbo_var.get())
        if hasattr(self, "interval_spin"):
            self.interval_spin.configure(
                from_=TURBO_SALE_MIN_INTERVAL if turbo else STANDARD_SALE_MIN_INTERVAL
            )
        try:
            value = float(self.interval_var.get())
        except (TypeError, ValueError):
            value = None
        if turbo:
            # 从标准模式切回极速时，值可能已被钳制为标准下限 3 秒；恢复上次极速间隔。
            if value is None or value < TURBO_SALE_MIN_INTERVAL or value >= STANDARD_SALE_MIN_INTERVAL:
                restore = (
                    getattr(self, "_last_turbo_interval", None)
                    or getattr(self.app, "_last_turbo_interval", None)
                    or ("%g" % TURBO_SALE_DEFAULT_INTERVAL)
                )
                try:
                    if float(restore) < TURBO_SALE_MIN_INTERVAL:
                        restore = "%g" % TURBO_SALE_DEFAULT_INTERVAL
                except (TypeError, ValueError):
                    restore = "%g" % TURBO_SALE_DEFAULT_INTERVAL
                self.interval_var.set(restore)
            self._last_turbo_interval = self.interval_var.get()
            try:
                self.app._last_turbo_interval = self._last_turbo_interval
            except Exception:
                pass
        else:
            if value is not None and TURBO_SALE_MIN_INTERVAL <= value < STANDARD_SALE_MIN_INTERVAL:
                self._last_turbo_interval = self.interval_var.get()
                try:
                    self.app._last_turbo_interval = self._last_turbo_interval
                except Exception:
                    pass
            if value is not None and value < STANDARD_SALE_MIN_INTERVAL:
                self.interval_var.set("%g" % STANDARD_SALE_MIN_INTERVAL)
        self._update_plan()

    def _on_observe_toggle(self):
        if not getattr(self, "observe_available", False):
            self.observe_var.set(False)
            return
        # 观测默认沿用当前冲刺时长（新默认 30 秒）；若仍是旧默认 180 秒则降到 60 秒，避免长跑触发 HTML 风控页。
        if self.observe_var.get():
            try:
                if abs(float(self.window_var.get()) - 180.0) < 1e-9:
                    self.window_var.set("60")
            except (TypeError, ValueError):
                pass
        self._refresh_experiment_tag()
        self._update_plan()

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
        turbo = bool(self.turbo_var.get()) if hasattr(self, "turbo_var") else False
        days = int(float(self.presale_days_var.get()))
        if not (0 <= lead <= 600):
            raise ValueError("开售前提前查票秒数应在 0 到 600 之间")
        if not (10 <= window <= 1800):
            raise ValueError("开售冲刺时长应在 10 到 1800 秒之间")
        if turbo and not (TURBO_SALE_MIN_INTERVAL <= interval <= 30):
            raise ValueError("极速开售冲刺间隔应在 0.1 到 30 秒之间")
        if not turbo and not (STANDARD_SALE_MIN_INTERVAL <= interval <= 30):
            raise ValueError("冲刺查票间隔应在 3 到 30 秒之间")
        if not (1 <= days <= 60):
            raise ValueError("提前天数应在 1 到 60 之间")
        return sale_dt, date_text, sale_time, lead, window, interval, days

    def _parse_post_window(self) -> float:
        """开售后捡漏缓速档时长（秒）；0 表示关闭（默认）。"""
        var = getattr(self, "post_window_var", None)
        if var is None:
            # 兼容旧测试/外部替身：没有该控件时按关闭处理。
            return 0.0
        try:
            seconds = float(var.get())
        except (TypeError, ValueError) as exc:
            raise ValueError("开售后捡漏缓速档应为 0 到 600 的秒数（0=关闭）") from exc
        if not (0 <= seconds <= 600):
            raise ValueError("开售后捡漏缓速档应为 0 到 600 的秒数（0=关闭）")
        return seconds

    def _update_plan(self, *_args):
        if not getattr(self, "_syncing_tag", False) and hasattr(self, "experiment_tag_box"):
            self._refresh_experiment_tag()
        try:
            sale_dt, date_text, sale_time, lead, window, interval, days = self._parse_timing()
            post_seconds = SaleModeDialog._parse_post_window(self)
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
        short_lead = "" if notice else _sale_short_lead_notice(sale_dt)
        display_notice = notice or short_lead
        self.expired_var.set(display_notice)
        if display_notice:
            if not self.warning_label.winfo_manager():
                self.warning_label.pack(fill="x", pady=(10, 0), before=self._actions_frame)
        elif self.warning_label.winfo_manager():
            self.warning_label.pack_forget()
        plan = (
            "计划：%s %s 开售；%s 开始待命，冲刺 %g 秒（至 %s），"
            "间隔 %g 秒，之后常规监控捡漏。\n开售日期按预售期 %d 天（含当天）估算，可修改；最终以 12306 公告为准。"
            % (
                date_text, sale_time, wake, window, end, interval, days,
            )
        )
        if short_lead:
            plan += "\n" + short_lead
        turbo = bool(self.turbo_var.get()) if hasattr(self, "turbo_var") else False
        regular_queries = max(1, int(window / interval)) if interval > 0 else 0
        boundary_probes = (
            int(round((TURBO_BURST_BEFORE + TURBO_BURST_AFTER) / TURBO_BURST_STAGGER)) + 1
        )
        if turbo:
            plan += (
                "\n节奏模式：极速开售已手动开启；冲刺窗口内预计约 %d 次常规查票 + %d 次开售边界探测"
                "（%d 连接 × %.0f ms 错峰）；仅开售窗口取消 3 秒/2.4 秒下限，交易默认 0.05 秒；"
                "限流自动退避并冷却。"
                % (
                    regular_queries, boundary_probes,
                    TURBO_BURST_CONNECTIONS, TURBO_BURST_STAGGER * 1000.0,
                )
            )
        else:
            plan += (
                "\n节奏模式：标准模式（极速开售默认关闭）；冲刺窗口内预计约 %d 次查票，"
                "保持原有保守下限；限流自动退避。"
                % regular_queries
            )
        if post_seconds > 0:
            try:
                post_interval = float(self.app.sale_cfg.get("post_window_interval", 2.0) or 2.0)
            except (AttributeError, TypeError, ValueError):
                post_interval = 2.0
            post_interval = max(0.5, post_interval)
            try:
                normal_interval = float(self.app.prefs.get("interval", "4") or 4)
            except (AttributeError, TypeError, ValueError):
                normal_interval = 4.0
            normal_interval = max(0.5, normal_interval)
            extra_queries = max(
                0, int(post_seconds / post_interval) - int(post_seconds / normal_interval)
            )
            plan += (
                "\n捡漏缓速档：已启用缓速档，预计额外 %d 次查询"
                "（冲刺结束后 %g 秒内约每 %g 秒查票，之后恢复常规监控）。"
                % (extra_queries, post_seconds, post_interval)
            )
        else:
            plan += "\n捡漏缓速档：未启用（默认关闭）。"
        try:
            last_sync = get_last_clock_sync()
        except Exception:
            last_sync = None
        if last_sync:
            try:
                offset_ms = float(last_sync.get("offset", 0.0)) * 1000.0
                unc_ms = float(last_sync.get("uncertainty", 0.0)) * 1000.0
                kind_label = "极速精校时" if last_sync.get("kind") == "precise" else "粗校时"
                plan += (
                    "\n最近校时（%s，以实测为准）：本机偏差 %+.0f ms，估算误差 ±%.0f ms。"
                    % (kind_label, offset_ms, unc_ms)
                )
            except (TypeError, ValueError):
                pass
        else:
            plan += "\n最近校时：暂无记录（开售预热时会自动粗校时；极速开售再用 4 连接精校时）。"
        try:
            priority_trains = tuple(getattr(self.target, "trains", ()) or ())
        except Exception:
            priority_trains = ()
        if len(priority_trains) > 1:
            plan += (
                "\n候选车次轮换：占座被容量原因拒绝的车次暂避 %.1f 秒，下一轮优先尝试下一个候选；"
                "其他候选都不可用时回退原车次。"
                % REJECTED_TRAIN_COOLDOWN_SECONDS
            )
        observe_only = bool(
            getattr(self, "observe_available", False) and hasattr(self, "observe_var") and self.observe_var.get()
        )
        if observe_only:
            plan += "\n只读观测（dry-run）：只记录 would_hit 与状态轨迹，不提交订单、不占座、不消耗退票次数。"
            if hasattr(self, "mode_banner"):
                self.mode_banner.configure(
                    text=sale_mode_banner_text(True), bg=GREEN_SOFT, fg=GREEN_DARK,
                )
                self.title("开售模式 · 预约开抢【只读观测 · 不下单】")
            if hasattr(self, "start_btn"):
                self.start_btn.configure(text="开始只读观测（不下单）")
        else:
            if hasattr(self, "mode_banner"):
                self.mode_banner.configure(
                    text=sale_mode_banner_text(
                        False, show_observe_hint=getattr(self, "observe_available", True)
                    ), bg=RED_SOFT, fg=RED_DARK,
                )
                self.title("开售模式 · 预约开抢【真实下单】")
            if hasattr(self, "start_btn"):
                self.start_btn.configure(text="开始真实抢票（会下单）")
        experiment_tag = (
            " ".join(str(self.experiment_tag_var.get() or "").split())[:60]
            if hasattr(self, "experiment_tag_var") else ""
        )
        if experiment_tag:
            plan += "\n实验标签：%s（仅用于本地遥测分组）" % experiment_tag
        self.plan_var.set(plan)

    def _start(self):
        try:
            sale_dt, date_text, sale_time, lead, window, interval, days = self._parse_timing()
            post_seconds = SaleModeDialog._parse_post_window(self)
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
        else:
            short_lead = _sale_short_lead_notice(sale_dt)
            if short_lead and not messagebox.askyesno(
                "开售时间很近",
                short_lead
                + "\n\n仍要现在开始吗？\n选择「否」将返回调整或等待一会儿再启动。",
                parent=self,
            ):
                return
        turbo_enabled = bool(self.turbo_var.get()) if hasattr(self, "turbo_var") else False
        self.app.sale_cfg.update({
            "sale_date": sale_dt.strftime("%Y-%m-%d"),
            "sale_time": sale_time,
            "presale_days": days,
            "sale_lead_seconds": lead,
            "sale_window_seconds": window,
            "post_window_fast_seconds": post_seconds,
            "turbo_sale": turbo_enabled,
            "sale_interval": interval,
        })
        if turbo_enabled:
            try:
                self.app._last_turbo_interval = self.interval_var.get()
            except Exception:
                pass
        observe_only = bool(
            getattr(self, "observe_available", False) and hasattr(self, "observe_var") and self.observe_var.get()
        )
        experiment_tag = (
            " ".join(str(self.experiment_tag_var.get() or "").split())[:60]
            if hasattr(self, "experiment_tag_var") else ""
        )
        try:
            self.app._pending_experiment_tag = experiment_tag
            self.app._last_experiment_tag = experiment_tag
        except Exception:
            pass
        self.app._save_preferences()
        self.destroy()
        self.app.start(MODE_OBSERVE if observe_only else MODE_SALE)

    def destroy(self):
        if getattr(self.app, "_sale_dialog", None) is self:
            self.app._sale_dialog = None
        super().destroy()

class NotifySettingsDialog(tk.Toplevel):
    """手机推送设置：Bark / Server酱 / 企业微信机器人；保存后可立即发送测试通知。"""

    def __init__(self, app: App):
        super().__init__(app)
        self.app = app
        cfg = getattr(getattr(app, "notifier", None), "config", None)
        self.title("通知设置 · 手机推送")
        self.geometry("900x600")
        self.minsize(820, 540)
        self.resizable(True, True)
        self.configure(bg=BG)
        self.transient(app)
        self.bark_var = tk.StringVar(value=str(getattr(cfg, "bark_url", "") or ""))
        self.serverchan_var = tk.StringVar(value=str(getattr(cfg, "serverchan_key", "") or ""))
        self.wecom_var = tk.StringVar(value=str(getattr(cfg, "wecom_webhook", "") or ""))
        self.feishu_var = tk.StringVar(value=str(getattr(cfg, "feishu_webhook", "") or ""))
        self.dingtalk_var = tk.StringVar(value=str(getattr(cfg, "dingtalk_webhook", "") or ""))
        self.custom_var = tk.StringVar(value=str(getattr(cfg, "custom_webhook", "") or ""))
        self.show_vars_var = tk.BooleanVar(value=False)
        self.status_var = tk.StringVar(value=self._status_text(cfg))
        self._secret_entries: list[ttk.Entry] = []

        DialogHeader(
            self, "通知设置 · 手机推送",
            "下单成功后立即推送到手机；支持 Bark、Server酱、企业微信、飞书、钉钉与自定义 Webhook",
        ).pack(fill="x")

        card = Card(self, padding=(22, 16))
        card.pack(fill="both", expand=True, padx=16, pady=14)
        self.notify_scroll = ScrollFrame(card.body, bg=SURFACE, horizontal=False, vertical=True)
        self.notify_scroll.pack(fill="both", expand=True)
        body = self.notify_scroll.inner

        top = tk.Frame(body, bg=SURFACE)
        top.pack(fill="x")
        tk.Label(
            top, textvariable=self.status_var, bg=PRIMARY_SOFT, fg=PRIMARY_DARK,
            font=("Microsoft YaHei UI", 10, "bold"), padx=12, pady=8, anchor="w",
        ).pack(side="left", fill="x", expand=True)
        tk.Checkbutton(
            top, text="显示密钥", variable=self.show_vars_var, command=self._toggle_show,
            bg=SURFACE, fg=TEXT_SECONDARY, activebackground=SURFACE,
            selectcolor=SURFACE, highlightthickness=0, bd=0,
            font=("Microsoft YaHei UI", 9), cursor="hand2",
        ).pack(side="right", padx=(10, 0))

        self._add_channel(
            body, "Bark（iPhone 推荐）", self.bark_var,
            "在 Bark App 复制你的推送地址（形如 https://api.day.app/你的Key），支持自建服务地址。",
        )
        self._add_channel(
            body, "Server酱（微信推送）", self.serverchan_var,
            "在 sct.ftqq.com 微信扫码登录后复制 SendKey（通常以 SCT 开头）。",
        )
        self._add_channel(
            body, "企业微信机器人（可选）", self.wecom_var,
            "企业微信群聊 → 添加群机器人 → 复制 Webhook 地址。",
        )
        self._add_channel(
            body, "飞书机器人（可选）", self.feishu_var,
            "飞书群 → 群机器人 → 自定义机器人 → 复制 Webhook 地址（https://open.feishu.cn/open-apis/bot/v2/hook/...）。",
        )
        self._add_channel(
            body, "钉钉机器人（可选）", self.dingtalk_var,
            "钉钉群 → 群机器人 → 自定义机器人 → 复制 Webhook 地址（https://oapi.dingtalk.com/robot/send?access_token=...）。",
        )
        self._add_channel(
            body, "自定义 Webhook（可选）", self.custom_var,
            '任意 https 地址；将 POST JSON {"title": 标题, "text": 正文}，HTTP 2xx 视为成功。',
        )

        tk.Label(
            body,
            text="保存后：下单成功会立刻推送订单号、车次、乘车人，并在 10 / 20 / 25 分钟提醒付款。\n"
                 "电脑关闭期间无法推送；未到期的付款提醒会在下次打开程序时恢复（需在到期前重新打开）。\n"
                 "密钥仅保存在本机 config.yaml（Windows 上用当前用户 DPAPI 加密存储）；不要分享配置文件或截图。",
            bg=SURFACE, fg=MUTED, justify="left", anchor="w", wraplength=800,
            font=("Microsoft YaHei UI", 9),
        ).pack(anchor="w", fill="x", pady=(12, 0))

        actions = tk.Frame(body, bg=SURFACE)
        actions.pack(fill="x", pady=(16, 0))
        ttk.Button(
            actions, text="取消", command=self.destroy, style="Ghost.TButton",
        ).pack(side="right")
        self.save_btn = ttk.Button(
            actions, text="仅保存", command=lambda: self._save(False), style="Soft.TButton",
        )
        self.save_btn.pack(side="right", padx=(0, 8))
        self.test_btn = ttk.Button(
            actions, text="保存并发送测试通知", command=lambda: self._save(True),
            style="Accent.TButton",
        )
        self.test_btn.pack(side="right", padx=(0, 8))

        self.bind("<Escape>", lambda event: self.destroy())
        self.update_idletasks()
        req_w = max(880, self.winfo_reqwidth())
        req_h = max(560, self.winfo_reqheight())
        screen_w = self.winfo_screenwidth()
        screen_h = self.winfo_screenheight()
        win_w = min(req_w, max(760, screen_w - 40))
        win_h = min(req_h, max(520, screen_h - 80))
        try:
            x = app.winfo_rootx() + max(20, (app.winfo_width() - win_w) // 2)
            y = app.winfo_rooty() + max(20, (app.winfo_height() - win_h) // 2)
        except Exception:
            x = max(0, (screen_w - win_w) // 2)
            y = max(0, (screen_h - win_h) // 2)
        x = max(0, min(int(x), max(0, screen_w - win_w)))
        y = max(0, min(int(y), max(0, screen_h - win_h)))
        self.geometry("%dx%d+%d+%d" % (win_w, win_h, x, y))
        self.minsize(min(760, win_w), min(500, win_h))
        self.grab_set()

    def _add_channel(self, parent, title: str, variable: tk.StringVar, hint: str):
        section = tk.Frame(parent, bg=SURFACE)
        section.pack(fill="x", pady=(12, 0))
        tk.Label(
            section, text=title, bg=SURFACE, fg=TEXT,
            font=("Microsoft YaHei UI", 10, "bold"),
        ).pack(anchor="w")
        entry = ttk.Entry(section, textvariable=variable, show="•", font=("Consolas", 9))
        entry.pack(fill="x", pady=(4, 2))
        self._secret_entries.append(entry)
        tk.Label(
            section, text=hint, bg=SURFACE, fg=MUTED, wraplength=800,
            justify="left", anchor="w", font=("Microsoft YaHei UI", 8),
        ).pack(anchor="w")

    def _toggle_show(self):
        show = "" if self.show_vars_var.get() else "•"
        for entry in self._secret_entries:
            try:
                entry.configure(show=show)
            except tk.TclError:
                pass

    @staticmethod
    def _status_text(cfg) -> str:
        names = []
        if getattr(cfg, "bark_url", ""):
            names.append("Bark")
        if getattr(cfg, "serverchan_key", ""):
            names.append("Server酱")
        if getattr(cfg, "wecom_webhook", ""):
            names.append("企业微信")
        if getattr(cfg, "feishu_webhook", ""):
            names.append("飞书")
        if getattr(cfg, "dingtalk_webhook", ""):
            names.append("钉钉")
        if getattr(cfg, "custom_webhook", ""):
            names.append("自定义Webhook")
        return ("当前已启用：" + "、".join(names)) if names else "当前未配置任何通知渠道（手机不会收到推送）"

    def _collect_config(self):
        raw = {
            "bark_url": self.bark_var.get().strip(),
            "serverchan_key": self.serverchan_var.get().strip(),
            "wecom_webhook": self.wecom_var.get().strip(),
            "feishu_webhook": self.feishu_var.get().strip(),
            "dingtalk_webhook": self.dingtalk_var.get().strip(),
            "custom_webhook": self.custom_var.get().strip(),
        }
        try:
            return parse_notify(raw)
        except ConfigError as exc:
            raise ValueError(str(exc)) from exc

    def _save(self, send_test: bool = False):
        try:
            cfg = self._collect_config()
        except ValueError as exc:
            messagebox.showwarning("通知设置需调整", str(exc), parent=self)
            return
        try:
            import app as app_module
            save_notify_config(app_module.CONFIG_FILE, cfg)
            reconfigure = getattr(self.app.notifier, "reconfigure", None)
            if callable(reconfigure):
                reconfigure(cfg)
        except Exception as exc:
            messagebox.showerror("保存通知设置失败", redact_text(str(exc)), parent=self)
            return
        self.status_var.set("已保存：" + self._status_text(cfg))
        self.app.log("通知设置已保存：" + self._status_text(cfg))
        if not send_test:
            return
        if not cfg.enabled:
            messagebox.showinfo(
                "通知设置",
                "尚未填写任何通知渠道；请至少填写 Bark、Server酱或企业微信之一，再发送测试通知。",
                parent=self,
            )
            return
        self.status_var.set("正在发送测试通知，请稍候 ...")
        try:
            self.test_btn.configure(state="disabled")
        except tk.TclError:
            pass
        threading.Thread(
            target=self._test_worker, args=(cfg,),
            name="ticket-notify-test", daemon=True,
        ).start()

    def _test_worker(self, cfg):
        failures = send_all_sync(
            cfg, "12306 通知测试",
            "这是一条来自 12306 个人抢票工具的测试通知。\n"
            "若你在手机收到这条消息，说明下单成功通知可以正常送达。",
        )
        try:
            self.app.events.put(("notify_test_done", (failures,)))
        except Exception:
            pass

    def on_test_done(self, failures):
        try:
            self.test_btn.configure(state="normal")
        except tk.TclError:
            pass
        if failures:
            self.status_var.set("测试完成，但以下渠道发送失败：" + "、".join(failures))
            messagebox.showwarning(
                "通知测试未全部成功",
                "以下渠道发送失败：%s\n请检查 Key/URL 是否正确、网络是否可用。"
                % "、".join(failures),
                parent=self,
            )
        else:
            self.status_var.set("测试通知已发送，请检查手机通知")
            messagebox.showinfo(
                "通知测试已发送",
                "测试通知已发送，请检查手机是否收到。\n若未收到，请检查手机通知权限或 Bark/Server酱配置。",
                parent=self,
            )

    def destroy(self):
        if getattr(self.app, "_notify_dialog", None) is self:
            self.app._notify_dialog = None
        super().destroy()

class PreviewDialog(tk.Toplevel):
    """统一预选列表：可购、候补、未起售车次都可多选并应用到行程偏好。"""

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
        header = DialogHeader(
            self, "可选票预览",
            "%s → %s   ·   %s" % (
                target.from_station, target.to_station, target.train_date
            ),
            subtitle_size=10, subtitle_fg="#D6E4F7",
        )
        header.pack(fill="x")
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
        if (getattr(event, "state", 0) & 0x0001) and self._last_click_iid in self.entries_ids():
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

    def entries_ids(self):
        return list(self.tree.get_children())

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
