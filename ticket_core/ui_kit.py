# -*- coding: utf-8 -*-
"""轻量界面组件与配色：只依赖 tkinter，供桌面端统一视觉语言。"""
from __future__ import annotations

import tkinter as tk
from tkinter import ttk


BG = "#F2F5FA"
SURFACE = "#FFFFFF"
SURFACE_ALT = "#F8FAFC"
ROW_BG = "#F8FAFC"

SIDEBAR = "#0F2747"
SIDEBAR_HOVER = "#17365E"
SIDEBAR_ACTIVE = "#1E3A8A"
SIDEBAR_TEXT = "#D6E4F7"
SIDEBAR_MUTED = "#8FA9C9"
SIDEBAR_LINE = "#274568"

NAVY = "#123A63"
PRIMARY = "#2563EB"
PRIMARY_HOVER = "#1D4ED8"
PRIMARY_DARK = "#1E40AF"
PRIMARY_SOFT = "#EAF2FF"

TEXT = "#0F172A"
TEXT_SECONDARY = "#334155"
MUTED = "#64748B"
BORDER = "#E2E8F0"
INPUT_BORDER = "#CBD5E1"

GREEN = "#0E9F6E"
GREEN_DARK = "#047857"
GREEN_SOFT = "#ECFDF5"
AMBER = "#D97706"
AMBER_DARK = "#B45309"
AMBER_SOFT = "#FFF7ED"
RED = "#DC2626"
RED_DARK = "#B91C1C"
RED_SOFT = "#FEF2F2"


def rounded_points(x1, y1, x2, y2, radius):
    """给 Canvas.create_polygon(smooth=True) 用的圆角矩形控制点。"""
    return [
        x1 + radius, y1,
        x2 - radius, y1,
        x2, y1,
        x2, y1 + radius,
        x2, y2 - radius,
        x2, y2,
        x2 - radius, y2,
        x1 + radius, y2,
        x1, y2,
        x1, y2 - radius,
        x1, y1 + radius,
        x1, y1,
    ]


class Card(tk.Frame):
    """带 1px 描边的白色卡片，内容放进 self.body。"""

    def __init__(self, master, padding=(18, 16), **kwargs):
        background = kwargs.pop("bg", SURFACE)
        super().__init__(
            master,
            bg=background,
            highlightbackground=BORDER,
            highlightcolor=BORDER,
            highlightthickness=1,
            bd=0,
            **kwargs,
        )
        self.body = tk.Frame(self, bg=background)
        self.body.pack(fill="both", expand=True, padx=padding[0], pady=padding[1])


class ScrollFrame(tk.Frame):
    """可滚动容器：内容放进 self.inner；空间不足时出现滚动条，而不是裁剪内容。"""

    def __init__(self, master, *, bg=SURFACE, horizontal=True, vertical=True, **kwargs):
        super().__init__(master, bg=bg, **kwargs)
        self._h_enabled = bool(horizontal)
        self._v_enabled = bool(vertical)
        self._scroll_state = None
        self._last_window_size = None
        self.canvas = tk.Canvas(self, bg=bg, highlightthickness=0, bd=0, relief="flat")
        self.vscroll = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.xscroll = ttk.Scrollbar(self, orient="horizontal", command=self.canvas.xview)
        self.canvas.configure(yscrollcommand=self.vscroll.set, xscrollcommand=self.xscroll.set)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        self.grid_rowconfigure(0, weight=1)
        self.grid_columnconfigure(0, weight=1)
        self.inner = tk.Frame(self.canvas, bg=bg)
        self._window = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")
        self.inner.bind("<Configure>", self._on_inner_configure)
        self.canvas.bind("<Configure>", self._on_canvas_configure)
        self.canvas.bind("<MouseWheel>", self._on_mousewheel)
        self.inner.bind("<MouseWheel>", self._on_mousewheel)

    def _on_inner_configure(self, _event=None):
        self._update_scroll()

    def _on_canvas_configure(self, _event=None):
        self._update_scroll()

    def _on_mousewheel(self, event):
        if not self._v_enabled:
            return
        try:
            delta = int(getattr(event, "delta", 0) or 0)
            if delta:
                self.canvas.yview_scroll(int(-1 * (delta / 120)), "units")
        except tk.TclError:
            pass

    def _update_scroll(self):
        try:
            if not self.winfo_exists():
                return
            view_w = self.canvas.winfo_width()
            view_h = self.canvas.winfo_height()
            if view_w <= 1 or view_h <= 1:
                return
            req_w = max(1, self.inner.winfo_reqwidth())
            req_h = max(1, self.inner.winfo_reqheight())
            target_w = max(view_w, req_w)
            target_h = max(view_h, req_h)
            if (target_w, target_h) != self._last_window_size:
                self.canvas.itemconfigure(self._window, width=target_w, height=target_h)
                self._last_window_size = (target_w, target_h)
            self.canvas.configure(scrollregion=(0, 0, target_w, target_h))
            need_v = self._v_enabled and req_h > view_h + 1
            need_h = self._h_enabled and req_w > view_w + 1
            state = (need_v, need_h, view_w, view_h, req_w, req_h)
            if state == self._scroll_state:
                return
            self._scroll_state = state
            if need_v:
                self.vscroll.grid(row=0, column=1, sticky="ns")
            else:
                self.vscroll.grid_remove()
            if need_h:
                self.xscroll.grid(row=1, column=0, sticky="ew")
            else:
                self.xscroll.grid_remove()
            self.after_idle(self._update_scroll)
        except tk.TclError:
            return


class DialogHeader(tk.Frame):
    """统一的深蓝弹窗标题栏，避免每个弹窗重复写 Label/padding 样板。"""

    def __init__(
        self, master, title: str, subtitle: str = "", *, height: int = 64,
        title_size: int = 15, subtitle_size: int = 9, padx: int = 22,
        subtitle_fg: str = "#BFDBFE", **kwargs,
    ):
        super().__init__(master, bg=NAVY, height=height, **kwargs)
        self.pack_propagate(False)
        tk.Label(
            self, text=title, bg=NAVY, fg="white",
            font=("Microsoft YaHei UI", title_size, "bold"),
        ).pack(side="left", padx=(padx, 0), pady=16)
        if subtitle:
            tk.Label(
                self, text=subtitle, bg=NAVY, fg=subtitle_fg,
                font=("Microsoft YaHei UI", subtitle_size),
            ).pack(side="left", padx=(12, 0), pady=(22, 12))


class LogoMark(tk.Canvas):
    """侧栏品牌标识：圆角蓝色方块 + 白色“票”字。"""

    def __init__(self, master, size=42):
        super().__init__(master, width=size, height=size, bg=SIDEBAR, highlightthickness=0)
        self.create_polygon(
            rounded_points(1, 1, size - 1, size - 1, size * 0.27),
            smooth=True,
            splinesteps=24,
            fill=PRIMARY,
            outline="",
        )
        self.create_text(
            size / 2, size / 2 - 1, text="票", fill="white",
            font=("Microsoft YaHei UI", max(12, int(size * 0.36)), "bold"),
        )


class NavItem(tk.Frame):
    """侧栏导航项：编号圆点 + 标题 + 当前页高亮。"""

    def __init__(self, master, badge: str, title: str, command):
        super().__init__(master, bg=SIDEBAR, height=48, cursor="hand2")
        self.pack_propagate(False)
        self.command = command
        self._active = False
        self._hover = False

        self.indicator = tk.Frame(self, bg=SIDEBAR, width=3)
        self.indicator.pack(side="right", fill="y")
        self.badge = tk.Canvas(
            self, width=30, height=30, bg=SIDEBAR, highlightthickness=0, cursor="hand2",
        )
        self.badge.pack(side="left", padx=(16, 12))
        self._circle = self.badge.create_oval(2, 2, 28, 28, fill="#173459", outline="")
        self._badge_text = self.badge.create_text(
            15, 15, text=badge, fill="#9DBBE0",
            font=("Microsoft YaHei UI", 8, "bold"),
        )
        self.label = tk.Label(
            self, text=title, bg=SIDEBAR, fg="#C9D9ED", anchor="w",
            font=("Microsoft YaHei UI", 10, "bold"), cursor="hand2",
        )
        self.label.pack(side="left", fill="both", expand=True)

        for widget in (self, self.badge, self.label, self.indicator):
            widget.bind("<Button-1>", self._clicked)
            widget.bind("<Enter>", self._enter)
            widget.bind("<Leave>", self._leave)

    def _clicked(self, _event=None):
        self.command()

    def _enter(self, _event=None):
        self._hover = True
        self._apply()

    def _leave(self, _event=None):
        self._hover = False
        self._apply()

    def _apply(self):
        if self._active:
            background = SIDEBAR_ACTIVE
            title_color = "#FFFFFF"
            circle_color = "#3B82F6"
            badge_color = "#FFFFFF"
            indicator_color = "#7DD3FC"
        elif self._hover:
            background = SIDEBAR_HOVER
            title_color = "#FFFFFF"
            circle_color = "#244B7A"
            badge_color = "#D6E4F7"
            indicator_color = SIDEBAR_HOVER
        else:
            background = SIDEBAR
            title_color = "#C9D9ED"
            circle_color = "#173459"
            badge_color = "#9DBBE0"
            indicator_color = SIDEBAR
        self.configure(bg=background)
        self.badge.configure(bg=background)
        self.label.configure(bg=background, fg=title_color)
        self.indicator.configure(bg=indicator_color)
        self.badge.itemconfigure(self._circle, fill=circle_color)
        self.badge.itemconfigure(self._badge_text, fill=badge_color)

    def set_active(self, active: bool):
        self._active = bool(active)
        self._apply()
