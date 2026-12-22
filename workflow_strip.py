# -*- coding: utf-8 -*-
"""首页三步流程条：填行程 → 候选体检 → 开售作战。"""
from __future__ import annotations

import tkinter as tk
from tkinter import ttk

from ui_kit import BG, BORDER, MUTED, PRIMARY, PRIMARY_DARK, PRIMARY_SOFT, SURFACE, TEXT


class WorkflowStrip(tk.Frame):
    def __init__(self, master, *, on_trip, on_check, on_start):
        super().__init__(master, bg=BG)
        self._steps = []
        steps = (
            ("01", "填行程", "出发/到达、日期、席别与乘车人", on_trip),
            ("02", "候选体检", "只读查询真实车次与余票状态", on_check),
            ("03", "开售作战", "到点自动抢票，结果实时显示", on_start),
        )
        for index, (number, title, detail, command) in enumerate(steps):
            card = tk.Frame(
                self, bg=SURFACE, highlightbackground=BORDER, highlightthickness=1,
            )
            card.pack(side="left", fill="x", expand=True, padx=(0 if index == 0 else 8, 0))
            number_label = tk.Label(
                card, text=number, bg=PRIMARY_SOFT, fg=PRIMARY_DARK,
                font=("Microsoft YaHei UI", 10, "bold"), width=3, pady=6,
            )
            number_label.pack(side="left", padx=(8, 8), pady=7)
            text = tk.Frame(card, bg=SURFACE)
            text.pack(side="left", fill="x", expand=True)
            ttk.Button(
                text, text=title, command=command, style="Ghost.TButton",
            ).pack(anchor="w")
            tk.Label(
                text, text=detail, bg=SURFACE, fg=MUTED, anchor="w",
                font=("Microsoft YaHei UI", 8),
            ).pack(anchor="w", pady=(0, 2))
            self._steps.append(card)
