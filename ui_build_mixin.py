# -*- coding: utf-8 -*-
"""App 的主界面构建方法（从 app.py 拆出的 UiBuildMixin，保持原有布局与行为）。"""
from __future__ import annotations

import datetime
import tkinter as tk
from tkinter import messagebox, scrolledtext, ttk

from app_preferences import SUCCESS_POLICY_LABELS, TOLERANCE_LABELS, TOLERANCE_OPTIONS
from domain import (
    MODE_BUY, MODE_WATCH, SEAT_CHOICES, SUCCESS_STOP_POLICIES, TRAIN_SORT_CODES, TRAIN_SORT_LABELS,
    TRAIN_TYPE_CODES, TRAIN_TYPE_LABELS,
)
from profile_config import IS_PUBLIC
from ui_dialogs import TimePicker, TimeRangePicker
from ui_kit import (
    AMBER, AMBER_DARK, AMBER_SOFT, BG, BORDER, Card, GREEN, GREEN_DARK,
    INPUT_BORDER, LogoMark, MUTED, NavItem, PRIMARY, PRIMARY_DARK, PRIMARY_HOVER,
    PRIMARY_SOFT, RED_DARK, RED_SOFT, ROW_BG, SIDEBAR, SIDEBAR_LINE, SIDEBAR_MUTED,
    ScrollFrame, SURFACE, SURFACE_ALT, TEXT, TEXT_SECONDARY,
)


class UiBuildMixin:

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
        self.update_btn = ttk.Button(
            right, text="检查新版本", command=self.check_update_now, style="Soft.TButton",
        )
        self.update_btn.pack(side="right", padx=(8, 0))
        self.account_chip = tk.Label(
            right, textvariable=self.account_chip_var, bg="#F1F5F9", fg=TEXT_SECONDARY,
            padx=12, pady=6, font=("Microsoft YaHei UI", 9, "bold"),
        )
        self.account_chip.pack(side="right")
        self.more_btn = ttk.Menubutton(right, text="更多 ▾", style="Soft.TButton")
        self.more_menu = tk.Menu(self.more_btn, tearoff=0)
        self.more_menu.add_command(label="通知设置", command=self.open_notify_settings)
        self.more_menu.add_command(label="官方候补", command=self.open_official_waitlist)
        self.more_menu.add_command(label="待核对订单", command=self.open_order_review)
        self.more_menu.add_command(label="检查新版本", command=self.check_update_now)
        self.more_btn.configure(menu=self.more_menu)
        self.more_btn.pack(side="right", padx=(8, 0))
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
            variable.trace_add("write", self._schedule_time_hint)
        self._on_time_mode_change()
        for variable in (
            self.depart_from_var, self.depart_to_var,
            self.arrive_from_var, self.arrive_to_var,
        ):
            variable.trace_add("write", self._schedule_dock_summary)
        for variable in (self.from_var, self.to_var):
            variable.trace_add("write", self._schedule_station_hint)
        self._update_station_rule_hint()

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

    def open_run_stats(self):
        """个人版运行统计面板（公开版强制关闭遥测，不提供此入口）。"""
        dialog = self.__dict__.get("_run_stats_dialog")
        if dialog is not None and dialog.winfo_exists():
            dialog.lift()
            dialog.focus_set()
            return
        from run_stats_dialog import RunStatsDialog
        self._run_stats_dialog = RunStatsDialog(self)

    def export_diagnostic_bundle(self):
        """一键导出脱敏诊断包（zip）到桌面；不含 Cookie/通知密钥，订单号与本机用户路径已打码。"""
        try:
            import diagnostics
            path = diagnostics.build_diagnostic_bundle()
        except Exception as exc:
            messagebox.showerror("导出失败", "导出诊断包失败：%s" % exc, parent=self)
            return
        self.log("已导出脱敏诊断包：%s" % path)
        messagebox.showinfo(
            "导出完成",
            "已导出脱敏诊断包（不含 Cookie/通知密钥，订单号已打码，可直接发给他人排障）：\n%s" % path,
            parent=self,
        )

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
            header, text="复制诊断摘要", command=self.copy_diagnostic_summary, style="Small.TButton",
        ).pack(side="right", padx=(6, 0))
        ttk.Button(
            header, text="复制日志", command=self._copy_logs, style="SmallAccent.TButton",
        ).pack(side="right")
        if not IS_PUBLIC:
            ttk.Button(
                header, text="运行统计", command=self.open_run_stats, style="Small.TButton",
            ).pack(side="right", padx=(0, 6))
        ttk.Button(
            header, text="导出诊断包", command=self.export_diagnostic_bundle, style="Small.TButton",
        ).pack(side="right", padx=(6, 0))
        import log_filters
        filter_row = tk.Frame(card.body, bg=SURFACE)
        filter_row.pack(fill="x", pady=(0, 6))
        tk.Label(
            filter_row, text="过滤日志：", bg=SURFACE, fg=TEXT_SECONDARY,
            font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(side="left")
        filter_entry = ttk.Entry(filter_row, textvariable=self.log_filter_var, width=28)
        filter_entry.pack(side="left", padx=(4, 8))
        filter_entry.bind("<Return>", lambda _event: self._apply_log_filter())
        ttk.Combobox(
            filter_row, textvariable=self.log_filter_category_var,
            values=list(log_filters.CATEGORIES), state="readonly", width=12,
        ).pack(side="left", padx=(0, 8))
        ttk.Button(
            filter_row, text="应用过滤", command=self._apply_log_filter, style="SmallAccent.TButton",
        ).pack(side="left")
        ttk.Button(
            filter_row, text="清除过滤", command=self._clear_log_filter, style="Small.TButton",
        ).pack(side="left", padx=(6, 0))
        tk.Label(
            filter_row, textvariable=self.log_filter_count_var, bg=SURFACE, fg=MUTED,
            font=("Microsoft YaHei UI", 8), anchor="w",
        ).pack(side="left", padx=(10, 0))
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

        presale_group = tk.Frame(controls, bg=SURFACE)
        presale_group.pack(side="left", padx=(22, 0))
        tk.Label(
            presale_group, text="开售前保活/预检", bg=SURFACE, fg=TEXT_SECONDARY,
            font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(anchor="w")
        tk.Checkbutton(
            presale_group,
            text=("定期探活并刷新票据（公开版默认关闭）" if IS_PUBLIC else "定期探活并刷新票据（默认开启）"),
            variable=self.presale_keepalive_var, command=self._on_presale_keepalive_toggle,
            bg=SURFACE, activebackground=SURFACE, fg=TEXT_SECONDARY,
            selectcolor=SURFACE, highlightthickness=0, bd=0,
            font=("Microsoft YaHei UI", 8), anchor="w",
        ).pack(anchor="w", pady=(4, 0))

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
