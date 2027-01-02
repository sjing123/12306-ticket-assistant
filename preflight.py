# -*- coding: utf-8 -*-
"""开抢前「条件检查清单」：汇总账号、乘车人、校时、预计请求量、待命提前量、节奏与候补提醒。

build_preflight_checklist(...) 为纯函数（可单测）；confirm_preflight(app, checklist) 弹窗供用户确认。
CLI 流程不调用本模块。
"""
from __future__ import annotations

import time
import tkinter as tk
from tkinter import ttk

LEVEL_LABELS = {"ok": "正常", "warn": "注意", "error": "必须调整", "info": "提示"}
_LEVEL_COLORS = {
    "ok": ("#ECFDF5", "#047857"),
    "warn": ("#FFFBEB", "#92400E"),
    "error": ("#FEF2F2", "#B91C1C"),
    "info": ("#EAF2FF", "#1D4ED8"),
}


def build_preflight_checklist(*, chosen, account_status, jobs, sale_cfg, interval,
                              now=None, last_sync=None, skipped=None) -> dict:
    """返回 {"items": [{"level","title","detail"}], "overall": ok|warn|error, "checked_at": epoch}。"""
    now = time.time() if now is None else float(now)
    items: list[dict] = []

    def add(level: str, title: str, detail: str):
        items.append({"level": level, "title": title, "detail": detail})

    chosen = list(chosen or [])
    status = dict(account_status or {})
    bad = [name for name in chosen if status.get(name) != "有效"]
    if bad:
        add("warn", "账号登录", "以下账号当前不是「有效」状态，本次会自动跳过：%s；其余有效账号照常运行。" % "、".join(bad))
    else:
        add("ok", "账号登录", "已勾选 %d 个账号，登录态均为「有效」。" % len(chosen))
    if skipped:
        add("warn", "自动跳过", "；".join(str(s) for s in skipped))

    targets = []
    for job in jobs or []:
        target = getattr(job, "target", None)
        if target is not None:
            targets.append(target)
    no_passengers = [
        str(getattr(job, "account_name", "?")) for job in (jobs or [])
        if not getattr(getattr(job, "target", None), "passengers", ())
    ]
    if no_passengers:
        add("error", "乘车人", "以下账号的任务未选择乘车人：%s（启动会被拦下）。" % "、".join(no_passengers))
    else:
        counts = sorted({len(getattr(t, "passengers", ()) or ()) for t in targets})
        add("ok", "乘车人", "已为 %d 个任务选择乘车人（每任务 %s 人）。" % (
            len(targets), "/".join(str(c) for c in counts) or "0",
        ))

    if isinstance(last_sync, dict) and last_sync:
        try:
            offset_ms = float(last_sync.get("offset", 0.0) or 0.0) * 1000.0
            unc_ms = float(last_sync.get("uncertainty", 0.0) or 0.0) * 1000.0
            kind = "毫秒级精校时" if last_sync.get("kind") == "precise" else "粗校时"
            level = "ok" if unc_ms <= 150 else "warn"
            add(level, "服务器校时", "最近一次%s：本机偏差 %+.0f ms，估算误差 ±%.0f ms（以实测为准；开售预热时会再次校时）。"
                % (kind, offset_ms, unc_ms))
        except (TypeError, ValueError):
            add("warn", "服务器校时", "最近校时记录无法解析；开售预热时会自动重新粗校时。")
    else:
        add("warn", "服务器校时", "暂无校时记录；开售预热时会自动粗校时（极速开售会再用 4 连接精校时）。")

    try:
        window = float(sale_cfg.get("sale_window_seconds", 30) or 30)
        lead = float(sale_cfg.get("sale_lead_seconds", 20) or 20)
        sale_interval = float(sale_cfg.get("sale_interval", 3.0) or 3.0)
        turbo = bool(sale_cfg.get("turbo_sale", False))
        post_fast = float(sale_cfg.get("post_window_fast_seconds", 0.0) or 0.0)
        post_interval = float(sale_cfg.get("post_window_interval", 2.0) or 2.0)
    except (TypeError, ValueError):
        window, lead, sale_interval, turbo = 30.0, 20.0, 3.0, False
        post_fast, post_interval = 0.0, 2.0
    queries = int(window / sale_interval) if sale_interval > 0 else 0
    detail = "冲刺窗口 %g 秒，冲刺阶段预估约 %d 次查票" % (window, queries)
    if turbo:
        detail += "，另有约 41 次开售边界探测（4 连接 × 25ms）"
    if post_fast > 0:
        detail += "；开售后捡漏缓速档 %g 秒（约每 %g 秒，预计额外约 %d 次查询）" % (
            post_fast, post_interval, max(0, int(post_fast / max(0.5, post_interval)) - int(post_fast / max(0.5, float(interval or 4)))),
        )
    detail += "。"
    add(
        "warn" if turbo else "ok", "开售节奏",
        ("极速开售已开启（请求更密，注意风控）；" if turbo else "标准节奏（极速开售关闭）；") + detail,
    )

    sale_epoch = None
    if targets:
        try:
            from server_clock import sale_start_epoch
            sale_epoch = min(sale_start_epoch(t) for t in targets)
        except Exception:
            sale_epoch = None
    if sale_epoch is None:
        add("warn", "开售时间", "无法从当前目标计算开售时刻；请确认已填写开售时间/日期。")
    else:
        remaining = sale_epoch - now
        if remaining > lead:
            add("ok", "待命提前量", "距开售 %.1f 秒，将在开售前 %g 秒开始待命查票。" % (remaining, lead))
        elif remaining > 0:
            add("warn", "待命提前量", "距开售仅 %.1f 秒，已进入/临近待命时间；预热与校时时间较紧。" % remaining)
        elif remaining > -window:
            add("warn", "待命提前量", "开售时刻已过 %.1f 秒，仍在冲刺窗口内，将按“已开售”状态直接开始。" % (-remaining))
        else:
            add("warn", "待命提前量", "开售时刻已过，且冲刺窗口已结束，将直接进入常规监控捡漏。")

    if sale_cfg.get("_from_scenario"):
        add("info", "场景快照节奏", "本次节奏来自场景方案快照：标准=间隔 3 秒 / 冲刺 30 秒；如与该方案期望不符，可先载入方案再手动调整。")

    add("info", "候补与支付提醒", "本工具只读识别候补、不自动提交候补、不自动支付；出票后请在 30 分钟内到 12306 手动支付。")

    overall = "error" if any(i["level"] == "error" for i in items) else (
        "warn" if any(i["level"] == "warn" for i in items) else "ok"
    )
    return {"items": items, "overall": overall, "checked_at": now}


def format_checklist_text(checklist: dict) -> str:
    lines = []
    for item in checklist.get("items") or []:
        lines.append("[%s] %s：%s" % (
            LEVEL_LABELS.get(item.get("level"), item.get("level")),
            item.get("title"), item.get("detail"),
        ))
    return "\n".join(lines)


class PreflightDialog(tk.Toplevel):
    """红/黄/绿/蓝分级的条件检查清单弹窗；按钮返回 True=仍然开始 / False=返回修改。"""

    def __init__(self, app, checklist: dict):
        super().__init__(app)
        self.app = app
        self.checklist = checklist or {}
        self.result = False
        self.title("开抢前条件检查清单")
        self.configure(bg="#F1F5F9")
        self.transient(app)
        self.resizable(True, True)
        overall = str(self.checklist.get("overall") or "ok")
        summary = {
            "ok": "全部检查通过，可以开始抢票。",
            "warn": "存在需要注意的事项（黄色）；确认无误后可点「仍然开始」。",
            "error": "存在必须调整的问题（红色）；建议先返回修改。",
        }.get(overall, "")
        tk.Label(
            self, text=summary, bg="#F1F5F9", fg="#0F172A", anchor="w", justify="left",
            font=("Microsoft YaHei UI", 11, "bold"), padx=16, pady=12,
        ).pack(fill="x")
        list_frame = tk.Frame(self, bg="#F1F5F9")
        list_frame.pack(fill="both", expand=True, padx=16, pady=(0, 8))
        for item in self.checklist.get("items") or []:
            level = str(item.get("level") or "info")
            bg, fg = _LEVEL_COLORS.get(level, _LEVEL_COLORS["info"])
            row = tk.Frame(list_frame, bg=bg, highlightthickness=1, highlightbackground="#E2E8F0")
            row.pack(fill="x", pady=3)
            tk.Label(
                row, text="[%s] %s" % (LEVEL_LABELS.get(level, level), item.get("title", "")),
                bg=bg, fg=fg, anchor="w", font=("Microsoft YaHei UI", 9, "bold"),
            ).pack(fill="x", padx=10, pady=(6, 0))
            tk.Label(
                row, text=str(item.get("detail", "")), bg=bg, fg="#334155", anchor="w",
                justify="left", wraplength=700, font=("Microsoft YaHei UI", 9),
            ).pack(fill="x", padx=10, pady=(1, 6))
        actions = tk.Frame(self, bg="#F1F5F9")
        actions.pack(fill="x", padx=16, pady=(4, 12))
        ttk.Button(actions, text="返回修改", command=self._cancel).pack(side="right")
        ttk.Button(actions, text="仍然开始", command=self._accept).pack(side="right", padx=(0, 8))
        self.protocol("WM_DELETE_WINDOW", self._cancel)
        self.bind("<Escape>", lambda event: self._cancel())
        self.geometry("780x560")
        self.minsize(640, 420)

    def _accept(self):
        self.result = True
        self.destroy()

    def _cancel(self):
        self.result = False
        self.destroy()


def confirm_preflight(app, checklist: dict) -> bool:
    """模态弹出条件检查清单；用户点「仍然开始」返回 True。"""
    dialog = PreflightDialog(app, checklist)
    try:
        app.wait_window(dialog)
    except Exception:
        pass
    return bool(getattr(dialog, "result", False))
