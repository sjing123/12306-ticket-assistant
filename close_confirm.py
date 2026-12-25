# -*- coding: utf-8 -*-
"""关闭窗口确认：让用户明确选择「保留到托盘」「退出程序」或「取消」，不默认驻留。"""
from __future__ import annotations

import tkinter as tk
from tkinter import ttk

from ui_kit import BG, Card, DialogHeader, MUTED, SURFACE, TEXT

ACTION_TRAY = "tray"
ACTION_EXIT = "exit"
ACTION_CANCEL = "cancel"


class CloseConfirmDialog(tk.Toplevel):
    def __init__(self, app, *, tray_available: bool = True):
        super().__init__(app)
        self.app = app
        self.tray_available = bool(tray_available)
        self.result = ACTION_CANCEL
        self.title("关闭窗口")
        self.configure(bg=BG)
        self._parent_centered = False
        try:
            if str(app.state()) in ("normal", "zoomed") and app.winfo_viewable():
                # 注意：不要调用 transient(app)。Windows 下父窗口刚由最小化还原时，
                # transient 子窗口会被 Tk 保持为 withdrawn（不可见），grab 后看起来像卡死。
                self._parent_centered = True
        except Exception:
            pass
        self.resizable(False, False)
        DialogHeader(self, "关闭窗口", "请选择要保留窗口在后台运行，还是直接退出程序").pack(fill="x")
        card = Card(self, padding=(20, 16))
        card.pack(fill="both", expand=True, padx=16, pady=14)
        body = card.body
        if self.tray_available:
            message = (
                "点右上角关闭后，程序可以继续留在系统托盘运行（预约启动与任务计时仍然有效），"
                "也可以现在直接退出。请选择："
            )
        else:
            message = "系统托盘当前不可用，关闭窗口将直接退出程序。是否现在退出？"
        tk.Label(
            body, text=message, bg=SURFACE, fg=TEXT, anchor="w", justify="left",
            wraplength=430, font=("Microsoft YaHei UI", 10),
        ).pack(fill="x", pady=(0, 12))
        buttons = tk.Frame(body, bg=SURFACE)
        buttons.pack(fill="x")
        self.action_buttons = {}
        if self.tray_available:
            keep_btn = ttk.Button(
                buttons, text="保留到托盘", style="Accent.TButton",
                command=lambda: self._choose(ACTION_TRAY),
            )
            keep_btn.pack(side="left")
            self.action_buttons[ACTION_TRAY] = keep_btn
        exit_btn = ttk.Button(
            buttons, text="退出程序", style="Danger.TButton" if not self.tray_available else "Soft.TButton",
            command=lambda: self._choose(ACTION_EXIT),
        )
        exit_btn.pack(side="left", padx=(8 if self.tray_available else 0, 0))
        self.action_buttons[ACTION_EXIT] = exit_btn
        cancel_btn = ttk.Button(
            buttons, text="取消", style="Ghost.TButton",
            command=lambda: self._choose(ACTION_CANCEL),
        )
        cancel_btn.pack(side="right")
        self.action_buttons[ACTION_CANCEL] = cancel_btn
        self.protocol("WM_DELETE_WINDOW", lambda: self._choose(ACTION_CANCEL))
        self.bind("<Escape>", lambda _event: self._choose(ACTION_CANCEL))
        # 居中到主窗口上方（失败时保持默认位置）。
        try:
            self.update_idletasks()
            width, height = 500, max(200, self.winfo_reqheight())
            if self._parent_centered and str(app.state()) in ("normal", "zoomed") and app.winfo_viewable():
                parent_x = app.winfo_rootx()
                parent_y = app.winfo_rooty()
                parent_w = app.winfo_width()
                parent_h = app.winfo_height()
                x = parent_x + max(0, (parent_w - width) // 2)
                y = parent_y + max(0, (parent_h - height) // 3)
            else:
                # 父窗口最小化/隐藏时不能用它的坐标，改为屏幕居中，确保对话框可见。
                x = max(0, (app.winfo_screenwidth() - width) // 2)
                y = max(0, (app.winfo_screenheight() - height) // 3)
            self.geometry("%dx%d+%d+%d" % (width, height, x, y))
        except Exception:
            pass

    def _choose(self, action: str) -> None:
        self.result = action if action in (ACTION_TRAY, ACTION_EXIT, ACTION_CANCEL) else ACTION_CANCEL
        try:
            self.grab_release()
        except Exception:
            pass
        try:
            self.destroy()
        except Exception:
            pass


def ask_close_action(app, *, tray_available: bool = True) -> str:
    """弹出关闭确认并返回 'tray' / 'exit' / 'cancel'；对话框异常时返回 cancel 不误退出。"""
    dialog = None
    try:
        dialog = CloseConfirmDialog(app, tray_available=tray_available)
        try:
            dialog.deiconify()
            dialog.attributes("-topmost", True)
            dialog.after(600, lambda: _safe_clear_topmost(dialog))
        except Exception:
            pass
        try:
            dialog.grab_set()
        except Exception:
            pass
        try:
            dialog.lift()
            dialog.focus_set()
            dialog.focus_force()
        except Exception:
            pass
        dialog.wait_window()
        return dialog.result or ACTION_CANCEL
    except Exception:
        if dialog is not None:
            try:
                dialog.destroy()
            except Exception:
                pass
        return ACTION_CANCEL


def _safe_clear_topmost(dialog) -> None:
    try:
        dialog.attributes("-topmost", False)
    except Exception:
        pass
