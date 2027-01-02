# -*- coding: utf-8 -*-
"""个人版「运行统计」面板：只读聚合 cache/telemetry/runs.jsonl，可导出 CSV / Markdown。"""
from __future__ import annotations

import os
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import run_stats
from ui_kit import BG, Card, DialogHeader, MUTED, SURFACE, TEXT


class RunStatsDialog(tk.Toplevel):
    def __init__(self, app):
        super().__init__(app)
        self.app = app
        self._records: list[dict] = []
        self._summary: dict = {}
        self.title("运行统计（个人版）")
        self.configure(bg=BG)
        self.resizable(True, True)
        self.transient(app)
        DialogHeader(
            self, "运行统计",
            "只读聚合本机 cache/telemetry/runs.jsonl：看结果分布、命中偏移、等待分配、限流/错误趋势，辅助调参。",
        ).pack(fill="x")
        card = Card(self, padding=(16, 12))
        card.pack(fill="both", expand=True, padx=16, pady=12)
        body = card.body
        self.path_var = tk.StringVar(value="数据源：" + run_stats.default_runs_path())
        tk.Label(
            body, textvariable=self.path_var, bg=SURFACE, fg=MUTED, anchor="w",
            justify="left", wraplength=760, font=("Microsoft YaHei UI", 8),
        ).pack(fill="x", pady=(0, 6))
        text_frame = tk.Frame(body, bg=SURFACE)
        text_frame.pack(fill="both", expand=True)
        self.text = tk.Text(
            text_frame, height=22, bg=SURFACE, fg=TEXT, relief="flat",
            font=("Microsoft YaHei UI", 9), wrap="word",
        )
        scroll = ttk.Scrollbar(text_frame, orient="vertical", command=self.text.yview)
        self.text.configure(yscrollcommand=scroll.set, state="disabled")
        scroll.pack(side="right", fill="y")
        self.text.pack(side="left", fill="both", expand=True)
        actions = tk.Frame(body, bg=SURFACE)
        actions.pack(fill="x", pady=(10, 0))
        ttk.Button(actions, text="刷新", command=self.refresh, style="Small.TButton").pack(side="left")
        ttk.Button(actions, text="导出 CSV", command=self._export_csv, style="Small.TButton").pack(side="left", padx=(6, 0))
        ttk.Button(actions, text="导出 Markdown", command=self._export_markdown, style="Small.TButton").pack(side="left", padx=(6, 0))
        ttk.Button(actions, text="关闭", command=self._close, style="Ghost.TButton").pack(side="right")
        self.protocol("WM_DELETE_WINDOW", self._close)
        self.bind("<Escape>", lambda event: self._close())
        self.geometry("840x620")
        self.minsize(720, 480)
        self.refresh()

    def refresh(self):
        self._records = run_stats.load_runs()
        self._summary = run_stats.aggregate_runs(self._records, limit=200)
        content = run_stats.format_summary(self._summary) + "\n\n" + run_stats.format_recent_table(self._records)
        try:
            self.text.configure(state="normal")
            self.text.delete("1.0", "end")
            self.text.insert("1.0", content)
            self.text.configure(state="disabled")
        except tk.TclError:
            pass

    def _export_csv(self):
        path = filedialog.asksaveasfilename(
            parent=self, defaultextension=".csv", initialfile="12306运行统计.csv",
            filetypes=[("CSV", "*.csv")],
        )
        if not path:
            return
        try:
            run_stats.export_runs_csv(self._records, path)
        except Exception as exc:
            messagebox.showwarning("导出失败", "导出 CSV 失败：%s" % exc, parent=self)
            return
        messagebox.showinfo("导出完成", "已导出 CSV：\n%s" % path, parent=self)

    def _export_markdown(self):
        path = filedialog.asksaveasfilename(
            parent=self, defaultextension=".md", initialfile="12306运行统计.md",
            filetypes=[("Markdown", "*.md")],
        )
        if not path:
            return
        try:
            run_stats.export_summary_markdown(self._summary, self._records, path)
        except Exception as exc:
            messagebox.showwarning("导出失败", "导出 Markdown 失败：%s" % exc, parent=self)
            return
        messagebox.showinfo("导出完成", "已导出 Markdown：\n%s" % path, parent=self)

    def _close(self):
        try:
            if getattr(self.app, "_run_stats_dialog", None) is self:
                self.app._run_stats_dialog = None
        except Exception:
            pass
        self.destroy()
