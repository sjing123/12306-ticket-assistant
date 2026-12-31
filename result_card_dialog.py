# -*- coding: utf-8 -*-
"""本轮战报结论卡：用大白话写清为什么没抢到，并给出一键下一步动作。"""
from __future__ import annotations

import tkinter as tk
from tkinter import ttk

from battle_report import build_battle_report
from domain import OUTCOME_UNCERTAIN
from error_guidance import suggest_next_step
from ui_kit import (
    AMBER_DARK, AMBER_SOFT, BG, Card, DialogHeader, GREEN_DARK, GREEN_SOFT,
    MUTED, RED_DARK, RED_SOFT, SURFACE, TEXT, ScrollFrame,
)


def build_result_summary(pairs, *, stop_requested=False):
    """兼容旧调用名：返回当前版本的本轮战报结构。"""
    return build_battle_report(pairs, stop_requested=stop_requested)


class ResultCardDialog(tk.Toplevel):
    def __init__(self, app, pairs, *, stop_requested=False):
        super().__init__(app)
        self.app = app
        self.summary = build_battle_report(pairs, stop_requested=stop_requested)
        self.title("本轮战报")
        self.configure(bg=BG)
        self.transient(app)
        self.resizable(True, True)
        self._wrap_length = 0
        self._wrap_labels = []
        self._wheel_widgets = []
        self._header = DialogHeader(self, "本轮战报", self.summary["title"])
        self._header.pack(fill="x")
        card = Card(self, padding=(20, 16))
        card.pack(fill="both", expand=True, padx=16, pady=14)
        body = card.body

        # 底部操作区固定在窗口下方，不随正文滚动，任何屏幕高度下都能直接点。
        self._footer = tk.Frame(body, bg=SURFACE)
        self._footer.pack(side="bottom", fill="x", pady=(12, 0))
        ttk.Button(
            self._footer, text="查看运行日志", style="Soft.TButton",
            command=lambda: (self.app._show_page("log"), self.destroy()),
        ).pack(side="left")
        ttk.Button(
            self._footer, text="复制诊断摘要", style="Soft.TButton",
            command=self._copy_diagnostic,
        ).pack(side="left", padx=(6, 0))
        self.order_review_button = None
        if any(
            getattr(outcome, "kind", "") == OUTCOME_UNCERTAIN
            for _job, outcome in pairs
        ):
            self.order_review_button = ttk.Button(
                self._footer, text="打开订单核对", style="Accent.TButton",
                command=self._open_order_review,
            )
            self.order_review_button.pack(side="left", padx=(6, 0))
        ttk.Button(self._footer, text="关闭", command=self.destroy, style="Ghost.TButton").pack(side="right")

        self.action_buttons = {}
        self._action_row = None
        actions = self.summary.get("actions") or []
        if self.summary.get("can_retry"):
            self._action_row = tk.Frame(body, bg=SURFACE)
            self._action_row.pack(side="bottom", fill="x", pady=(14, 0))
            for key, label, style, command in (
                ("continue_watch", "继续蹲守", "Accent.TButton", self._continue_watch),
                ("relax_requery", "放宽条件重查", "Warm.TButton", self._relax_and_requery),
                ("open_waitlist", "打开官方候补页", "Soft.TButton", self._open_waitlist),
            ):
                button = ttk.Button(self._action_row, text=label, style=style, command=command)
                button.pack(side="left", padx=(0, 6))
                self.action_buttons[key] = button

        # 正文放进纵向滚动容器：屏幕够高时自动完整展开（不出现滚动条）；
        # 内容超长或屏幕较矮时出现纵向滚动条，不会裁剪内容。
        self._content_scroll = ScrollFrame(body, bg=SURFACE, horizontal=False, vertical=True)
        self._content_scroll.pack(fill="both", expand=True)
        self._bind_wheel(self._content_scroll.inner)
        self._bind_wheel(self._content_scroll.canvas)
        content = self._content_scroll.inner

        tone = self.summary["tone"]
        bg, fg = {
            "success": (GREEN_SOFT, GREEN_DARK),
            "warn": (AMBER_SOFT, AMBER_DARK),
            "error": (RED_SOFT, RED_DARK),
        }.get(tone, ("#EEF4FC", TEXT))
        title_label = tk.Label(
            content, text=self.summary["title"], bg=bg, fg=fg, anchor="w", padx=12, pady=8,
            wraplength=760, justify="left", font=("Microsoft YaHei UI", 12, "bold"),
        )
        title_label.pack(fill="x", pady=(0, 10))
        self._wrap_labels.append(title_label)
        self._bind_wheel(title_label)

        text_holder = tk.Frame(content, bg=SURFACE)
        text_holder.pack(fill="both", expand=True)
        self._bind_wheel(text_holder)
        for line in self.summary.get("lines", []):
            if not str(line).strip():
                spacer = tk.Frame(text_holder, bg=SURFACE, height=4)
                spacer.pack(fill="x")
                self._bind_wheel(spacer)
                continue
            label = tk.Label(
                text_holder, text=line, bg=SURFACE, fg=TEXT, anchor="w", justify="left",
                wraplength=760, font=("Microsoft YaHei UI", 9),
            )
            label.pack(fill="x", pady=1)
            self._wrap_labels.append(label)
            self._bind_wheel(label)

        if actions:
            label = tk.Label(
                content, text="下一步建议", bg=SURFACE, fg=MUTED, anchor="w",
                font=("Microsoft YaHei UI", 9, "bold"),
            )
            label.pack(anchor="w", pady=(12, 4))
            self._bind_wheel(label)
            for action in actions:
                label = tk.Label(
                    content, text="• " + action, bg=SURFACE, fg=TEXT, anchor="w", justify="left",
                    wraplength=760, font=("Microsoft YaHei UI", 9),
                )
                label.pack(fill="x", pady=1)
                self._wrap_labels.append(label)
                self._bind_wheel(label)

        guidance = []
        for job, outcome in pairs:
            tip = suggest_next_step(
                str(getattr(outcome, "message", "") or ""),
                str(getattr(outcome, "kind", "") or ""),
                mode=str(getattr(job, "mode", "") or ""),
            )
            if tip and tip not in guidance:
                guidance.append(tip)
        self.guidance = guidance
        if guidance:
            label = tk.Label(
                content, text="下一步怎么办", bg=SURFACE, fg=MUTED, anchor="w",
                font=("Microsoft YaHei UI", 9, "bold"),
            )
            label.pack(anchor="w", pady=(12, 4))
            self._bind_wheel(label)
            for tip in guidance:
                label = tk.Label(
                    content, text="• " + tip, bg=SURFACE, fg=TEXT, anchor="w", justify="left",
                    wraplength=760, font=("Microsoft YaHei UI", 9),
                )
                label.pack(fill="x", pady=1)
                self._wrap_labels.append(label)
                self._bind_wheel(label)

        self.bind("<Escape>", lambda event: self.destroy())
        # 根据屏幕可用高度决定窗口尺寸：先给初始宽度，计算换行后按内容高度自适应。
        screen_w = int(self.winfo_screenwidth())
        screen_h = int(self.winfo_screenheight())
        self._win_width = min(880, max(680, screen_w - 80))
        self.geometry("%dx600" % self._win_width)
        self.minsize(min(720, self._win_width), min(420, max(360, screen_h - 80)))
        self._apply_wrap_length(max(360, self._win_width - 112))
        self._content_scroll.canvas.bind(
            "<Configure>", self._on_content_resize, add="+",
        )
        self._fit_dialog_height()
        self.after_idle(self._fit_dialog_height)

    def _bind_wheel(self, widget) -> None:
        try:
            widget.bind("<MouseWheel>", self._on_mousewheel, add="+")
        except tk.TclError:
            pass

    def _on_mousewheel(self, event):
        try:
            delta = int(getattr(event, "delta", 0) or 0)
            if delta:
                self._content_scroll.canvas.yview_scroll(int(-1 * (delta / 120)), "units")
        except tk.TclError:
            pass

    def _apply_wrap_length(self, width: int) -> None:
        width = max(360, int(width))
        if width == self._wrap_length:
            return
        self._wrap_length = width
        for label in self._wrap_labels:
            try:
                label.configure(wraplength=width)
            except tk.TclError:
                pass

    def _on_content_resize(self, event=None) -> None:
        try:
            width = int(event.width) if event is not None else self._content_scroll.canvas.winfo_width()
            if width > 1:
                self._apply_wrap_length(max(360, width - 24))
                self.after_idle(self._fit_dialog_height)
        except Exception:
            pass

    def _fit_dialog_height(self) -> None:
        try:
            self.update_idletasks()
            content_h = max(1, int(self._content_scroll.inner.winfo_reqheight()))
            screen_h = int(self.winfo_screenheight())
            screen_w = int(self.winfo_screenwidth())
            avail_h = max(360, screen_h - 80)
            chrome = int(self._header.winfo_reqheight()) + 28 + 32
            chrome += int(self._footer.winfo_reqheight()) + 12
            if self._action_row is not None:
                chrome += int(self._action_row.winfo_reqheight()) + 14
            chrome += 4
            desired = max(420, chrome + content_h)
            win_h = min(desired, avail_h)
            x = max(0, (screen_w - self._win_width) // 2)
            y = max(0, (screen_h - win_h) // 2)
            self.geometry("%dx%d+%d+%d" % (self._win_width, win_h, x, y))
        except (tk.TclError, ValueError):
            pass

    def _continue_watch(self):
        self.destroy()
        self.app.continue_watch(10)

    def _relax_and_requery(self):
        target = self.summary.get("relax_target")
        report = self.summary.get("relax_report")
        self.destroy()
        self.app.relax_and_requery(target, report)

    def _open_waitlist(self):
        self.app.open_official_waitlist()

    def _open_order_review(self):
        try:
            self.app.open_order_review()
        except Exception:
            return
        self.destroy()

    def _copy_diagnostic(self):
        try:
            self.app.copy_diagnostic_summary()
        except Exception:
            pass
