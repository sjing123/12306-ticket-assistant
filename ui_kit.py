# -*- coding: utf-8 -*-
"""轻量界面组件与配色：只依赖 tkinter，供桌面端统一视觉语言。"""
from __future__ import annotations

import tkinter as tk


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
