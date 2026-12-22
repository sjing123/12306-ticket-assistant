# -*- coding: utf-8 -*-
"""本轮抢票结论卡：把运行结果、原因和下一步建议集中显示。"""
from __future__ import annotations

import tkinter as tk
from tkinter import ttk

from ui_kit import (
    AMBER_DARK, AMBER_SOFT, BG, Card, DialogHeader, GREEN_DARK, GREEN_SOFT,
    MUTED, RED_DARK, RED_SOFT, SURFACE, TEXT,
)


def build_result_summary(pairs, *, stop_requested=False):
    ordered = [(j, o) for j, o in pairs if getattr(o, "kind", "") == "ordered"]
    uncertain = [(j, o) for j, o in pairs if getattr(o, "kind", "") == "uncertain"]
    auth = [(j, o) for j, o in pairs if getattr(o, "kind", "") == "auth"]
    errors = [(j, o) for j, o in pairs if getattr(o, "kind", "") == "error"]
    constrained = [(j, o) for j, o in pairs if getattr(o, "kind", "") == "exhausted"]
    stopped = [(j, o) for j, o in pairs if getattr(o, "kind", "") == "stopped"]
    if ordered:
        title, tone = "本轮已抢到票", "success"
        lines = [
            "账号 %s：订单号 %s" % (j.account_name, ", ".join(getattr(o, "order_ids", ()) or ()) or "见 12306")
            for j, o in ordered
        ]
        actions = ["立即到 12306 完成支付（30 分钟内）", "不付款请及时取消订单"]
    elif uncertain:
        title, tone = "订单结果待核对", "warn"
        lines = ["记录 #%s：%s" % (getattr(o, "run_id", "?"), getattr(o, "message", "")) for _, o in uncertain]
        actions = ["点击「待核对」打开核对窗口", "确认无单 → 标记无单；已有订单 → 填写订单号"]
    elif auth:
        title, tone = "登录态失效", "warn"
        lines = [getattr(o, "message", "") or "需要重新登录" for _, o in auth[:3]]
        actions = ["点击右上角「扫码登录」重新登录", "检查完成后重试"]
    elif errors:
        title, tone = "任务异常结束", "error"
        lines = [getattr(o, "message", "") or "未知异常" for _, o in errors[:3]]
        actions = ["查看运行日志确认错误", "修正后重试"]
    elif constrained:
        title, tone = "本轮未抢到票", "warn"
        lines = ["达到轮询上限；大多为当前条件下无直接余票。"]
        actions = ["打开「候选组合 / 条件体检」做只读查询", "放宽时间窗/席别/站对，或到 12306 提交官方候补"]
    else:
        title, tone = ("已停止" if stop_requested or stopped else "本轮结束"), "neutral"
        lines = [getattr(o, "message", "") for _, o in stopped[:2] if getattr(o, "message", "")]
        actions = ["可修改条件后重新开始"]
    if uncertain and ordered:
        lines.append("另有 %d 条待核对记录，请到「待核对」处理。" % len(uncertain))
    if len(pairs) > 1:
        lines.append("账号任务合计：%d 个（成功 %d / 待核对 %d / 其他 %d）"
                     % (len(pairs), len(ordered), len(uncertain), len(pairs) - len(ordered) - len(uncertain)))
    return {"title": title, "tone": tone, "lines": lines, "actions": actions}


class ResultCardDialog(tk.Toplevel):
    def __init__(self, app, pairs, *, stop_requested=False):
        super().__init__(app)
        self.app = app
        self.summary = build_result_summary(pairs, stop_requested=stop_requested)
        self.title("本轮结论")
        self.configure(bg=BG)
        self.transient(app)
        self.resizable(True, True)
        DialogHeader(self, "本轮结论", self.summary["title"]).pack(fill="x")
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
            font=("Microsoft YaHei UI", 12, "bold"),
        ).pack(fill="x", pady=(0, 10))
        for line in self.summary["lines"]:
            tk.Label(
                body, text=line, bg=SURFACE, fg=TEXT, anchor="w", justify="left",
                wraplength=620, font=("Microsoft YaHei UI", 9),
            ).pack(fill="x", pady=2)
        tk.Label(
            body, text="下一步建议", bg=SURFACE, fg=MUTED, anchor="w",
            font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(anchor="w", pady=(12, 4))
        for action in self.summary["actions"]:
            tk.Label(
                body, text="• " + action, bg=SURFACE, fg=TEXT, anchor="w", justify="left",
                wraplength=620, font=("Microsoft YaHei UI", 9),
            ).pack(fill="x", pady=1)
        actions = tk.Frame(body, bg=SURFACE)
        actions.pack(fill="x", pady=(14, 0))
        ttk.Button(
            actions, text="查看运行日志", style="Soft.TButton",
            command=lambda: (self.app._show_page("log"), self.destroy()),
        ).pack(side="left")
        ttk.Button(actions, text="关闭", command=self.destroy, style="Ghost.TButton").pack(side="right")
        self.bind("<Escape>", lambda event: self.destroy())
        self.update_idletasks()
        self.geometry("700x420")
        self.minsize(620, 360)
