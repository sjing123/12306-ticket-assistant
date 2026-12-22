# -*- coding: utf-8 -*-
"""UNKNOWN/待核对订单的人工核对界面：明确处理为无单或已有订单。"""
from __future__ import annotations

import tkinter as tk
import webbrowser
from tkinter import messagebox, simpledialog, ttk

from logging_utils import redact_text
from state import UNRESOLVED_PHASES
from ui_kit import BG, Card, DialogHeader, MUTED, PRIMARY, PRIMARY_DARK, PRIMARY_SOFT, SURFACE, TEXT, TEXT_SECONDARY


OFFICIAL_ORDER_URL = "https://kyfw.12306.cn/otn/view/index.html"


class OrderReviewDialog(tk.Toplevel):
    """列出待核对记录；只有用户明确确认后才解除 UNKNOWN 阻断。"""

    def __init__(self, app, journal, records=None):
        super().__init__(app)
        self.app = app
        self.journal = journal
        self.title("订单核对 · 待核对记录")
        self.configure(bg=BG)
        self.resizable(True, True)
        self.transient(app)
        self._records = self._load_records(records)
        DialogHeader(
            self, "订单核对",
            "提交结果不明确时不会自动重试；请先在 12306 核对，再明确标记无单或填写订单号",
        ).pack(fill="x")
        card = Card(self, padding=(18, 14))
        card.pack(fill="both", expand=True, padx=16, pady=14)
        self.body = card.body
        self._build_body()
        self.bind("<Escape>", lambda event: self.destroy())
        self.update_idletasks()
        self.geometry("860x560")
        self.minsize(720, 420)
        self.grab_set()

    def _load_records(self, records):
        if records is not None:
            return list(records)
        return [
            run for run in self.journal.list_runs(limit=100)
            if run.phase in UNRESOLVED_PHASES
        ]

    def _build_body(self):
        for child in self.body.winfo_children():
            child.destroy()
        top = tk.Frame(self.body, bg=PRIMARY_SOFT)
        top.pack(fill="x", pady=(0, 10))
        tk.Label(
            top, text="待核对记录：%d 条。请打开 12306「我的订单 → 未完成/待支付订单」核对。" % len(self._records),
            bg=PRIMARY_SOFT, fg=PRIMARY_DARK, anchor="w", justify="left",
            font=("Microsoft YaHei UI", 9, "bold"), padx=10, pady=8,
        ).pack(side="left", fill="x", expand=True)
        ttk.Button(
            top, text="打开 12306 订单页", style="Soft.TButton",
            command=lambda: webbrowser.open(OFFICIAL_ORDER_URL),
        ).pack(side="right", padx=(8, 8), pady=4)
        if not self._records:
            tk.Label(
                self.body, text="当前没有待核对记录。", bg=SURFACE, fg=MUTED,
                font=("Microsoft YaHei UI", 11), pady=30,
            ).pack(anchor="center")
            ttk.Button(self.body, text="关闭", command=self.destroy, style="Ghost.TButton").pack(
                side="bottom", anchor="e", pady=(12, 0)
            )
            return
        # 记录数量通常很少；直接逐行显示，重要字段保持可读。
        for run in self._records:
            row = tk.Frame(self.body, bg=SURFACE, highlightbackground="#D7E0EC", highlightthickness=1)
            row.pack(fill="x", pady=(0, 8))
            info = (
                "记录 #%s｜账号 %s｜阶段 %s｜车次 %s｜席别 %s｜%s\n%s"
                % (
                    run.id, run.account, run.phase, run.train_code or "-",
                    run.seat or "-", run.updated_at, run.last_error or run.order_id or "",
                )
            )
            tk.Label(
                row, text=info, bg=SURFACE, fg=TEXT, justify="left", anchor="w",
                wraplength=620, font=("Microsoft YaHei UI", 9),
            ).pack(side="left", fill="x", expand=True, padx=10, pady=8)
            actions = tk.Frame(row, bg=SURFACE)
            actions.pack(side="right", padx=(6, 10), pady=6)
            ttk.Button(
                actions, text="确认无单", style="Soft.TButton",
                command=lambda rid=run.id: self._resolve_no_order(rid),
            ).pack(side="top", fill="x", pady=(0, 4))
            ttk.Button(
                actions, text="已有订单…", style="Accent.TButton",
                command=lambda r=run: self._resolve_ordered(r),
            ).pack(side="top", fill="x")
        ttk.Button(self.body, text="关闭", command=self.destroy, style="Ghost.TButton").pack(
            side="bottom", anchor="e", pady=(10, 0)
        )

    def _resolve_no_order(self, run_id: int):
        if not messagebox.askyesno(
            "确认无单",
            "请确认你已在 12306 官方订单页核对：\n记录 #%s 没有对应订单。\n\n确认标记为「无单」并解除阻断？" % run_id,
            parent=self,
        ):
            return
        try:
            self.journal.manual_resolve(run_id, no_order=True)
        except Exception as exc:
            messagebox.showerror("解除失败", redact_text(str(exc)), parent=self)
            return
        self.app.log("记录 #%s 已人工确认无单并解除阻断" % run_id)
        self._records = [r for r in self._records if r.id != run_id]
        self._build_body()

    def _resolve_ordered(self, run):
        order_id = simpledialog.askstring(
            "填写订单号",
            "输入 12306 订单页显示的订单号（记录 #%s）：" % run.id,
            parent=self,
        )
        if not order_id or not order_id.strip():
            return
        order_id = order_id.strip()
        try:
            self.journal.manual_resolve(run.id, no_order=False, order_id=order_id)
        except Exception as exc:
            messagebox.showerror("保存失败", redact_text(str(exc)), parent=self)
            return
        self.app.log("记录 #%s 已人工确认有单，订单号 %s；请在 30 分钟内到 12306 支付" % (run.id, order_id))
        self._records = [r for r in self._records if r.id != run.id]
        self._build_body()
