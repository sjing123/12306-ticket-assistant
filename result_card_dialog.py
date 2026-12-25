# -*- coding: utf-8 -*-
"""本轮战报结论卡：用大白话写清为什么没抢到，并给出一键下一步动作。"""
from __future__ import annotations

import tkinter as tk
from tkinter import ttk

from battle_report import build_battle_report
from error_guidance import suggest_next_step
from ui_kit import (
    AMBER_DARK, AMBER_SOFT, BG, Card, DialogHeader, GREEN_DARK, GREEN_SOFT,
    MUTED, RED_DARK, RED_SOFT, SURFACE, TEXT,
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
        DialogHeader(self, "本轮战报", self.summary["title"]).pack(fill="x")
        card = Card(self, padding=(20, 16))
        card.pack(fill="both", expand=True, padx=16, pady=14)
        body = card.body
        tone = self.summary["tone"]
        bg, fg = {
            "success": (GREEN_SOFT, GREEN_DARK),
            "warn": (AMBER_SOFT, AMBER_DARK),
            "error": (RED_SOFT, RED_DARK),
        }.get(tone, ("#EEF4FC", TEXT))
        tk.Label(
            body, text=self.summary["title"], bg=bg, fg=fg, anchor="w", padx=12, pady=8,
            wraplength=690, justify="left", font=("Microsoft YaHei UI", 12, "bold"),
        ).pack(fill="x", pady=(0, 10))
        text_holder = tk.Frame(body, bg=SURFACE)
        text_holder.pack(fill="both", expand=True)
        for line in self.summary.get("lines", []):
            if not str(line).strip():
                tk.Frame(text_holder, bg=SURFACE, height=4).pack(fill="x")
                continue
            tk.Label(
                text_holder, text=line, bg=SURFACE, fg=TEXT, anchor="w", justify="left",
                wraplength=690, font=("Microsoft YaHei UI", 9),
            ).pack(fill="x", pady=1)
        actions = self.summary.get("actions") or []
        if actions:
            tk.Label(
                body, text="下一步建议", bg=SURFACE, fg=MUTED, anchor="w",
                font=("Microsoft YaHei UI", 9, "bold"),
            ).pack(anchor="w", pady=(12, 4))
            for action in actions:
                tk.Label(
                    body, text="• " + action, bg=SURFACE, fg=TEXT, anchor="w", justify="left",
                    wraplength=690, font=("Microsoft YaHei UI", 9),
                ).pack(fill="x", pady=1)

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
            tk.Label(
                body, text="下一步怎么办", bg=SURFACE, fg=MUTED, anchor="w",
                font=("Microsoft YaHei UI", 9, "bold"),
            ).pack(anchor="w", pady=(12, 4))
            for tip in guidance:
                tk.Label(
                    body, text="• " + tip, bg=SURFACE, fg=TEXT, anchor="w", justify="left",
                    wraplength=690, font=("Microsoft YaHei UI", 9),
                ).pack(fill="x", pady=1)

        self.action_buttons = {}
        if self.summary.get("can_retry"):
            action_row = tk.Frame(body, bg=SURFACE)
            action_row.pack(fill="x", pady=(14, 0))
            for key, label, style, command in (
                ("continue_watch", "继续蹲守", "Accent.TButton", self._continue_watch),
                ("relax_requery", "放宽条件重查", "Warm.TButton", self._relax_and_requery),
                ("open_waitlist", "打开官方候补页", "Soft.TButton", self._open_waitlist),
            ):
                button = ttk.Button(action_row, text=label, style=style, command=command)
                button.pack(side="left", padx=(0, 6))
                self.action_buttons[key] = button
        footer = tk.Frame(body, bg=SURFACE)
        footer.pack(fill="x", pady=(12, 0))
        ttk.Button(
            footer, text="查看运行日志", style="Soft.TButton",
            command=lambda: (self.app._show_page("log"), self.destroy()),
        ).pack(side="left")
        ttk.Button(
            footer, text="复制诊断摘要", style="Soft.TButton",
            command=self._copy_diagnostic,
        ).pack(side="left", padx=(6, 0))
        ttk.Button(footer, text="关闭", command=self.destroy, style="Ghost.TButton").pack(side="right")
        self.bind("<Escape>", lambda event: self.destroy())
        self.update_idletasks()
        lines = len(self.summary.get("lines", [])) + len(actions) + len(guidance)
        height = min(780, max(430, 330 + lines * 22))
        self.geometry("800x%d" % height)
        self.minsize(680, 430)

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

    def _copy_diagnostic(self):
        try:
            self.app.copy_diagnostic_summary()
        except Exception:
            pass
