# -*- coding: utf-8 -*-
"""手机推送设置对话框：Bark / Server酱 / 企业微信机器人。"""
from __future__ import annotations

import threading
import tkinter as tk
from tkinter import messagebox, ttk

from errors import ConfigError
from logging_utils import redact_text
from notify import send_all_sync
from settings import parse_notify, save_notify_config
from ui_kit import (
    BG, Card, DialogHeader, MUTED, PRIMARY_DARK, PRIMARY_SOFT, SURFACE, TEXT,
    TEXT_SECONDARY,
)


class NotifySettingsDialog(tk.Toplevel):
    """手机推送设置：Bark / Server酱 / 企业微信机器人；保存后可立即发送测试通知。"""

    def __init__(self, app):
        super().__init__(app)
        self.app = app
        cfg = getattr(getattr(app, "notifier", None), "config", None)
        self.title("通知设置 · 手机推送")
        self.geometry("900x600")
        self.minsize(820, 540)
        self.resizable(True, True)
        self.configure(bg=BG)
        self.transient(app)
        self.bark_var = tk.StringVar(value=str(getattr(cfg, "bark_url", "") or ""))
        self.serverchan_var = tk.StringVar(value=str(getattr(cfg, "serverchan_key", "") or ""))
        self.wecom_var = tk.StringVar(value=str(getattr(cfg, "wecom_webhook", "") or ""))
        self.show_vars_var = tk.BooleanVar(value=False)
        self.status_var = tk.StringVar(value=self._status_text(cfg))
        self._secret_entries: list[ttk.Entry] = []

        DialogHeader(
            self, "通知设置 · 手机推送",
            "下单成功后立即推送到手机；支持 Bark、Server酱、企业微信机器人",
        ).pack(fill="x")

        card = Card(self, padding=(22, 16))
        card.pack(fill="both", expand=True, padx=16, pady=14)
        body = card.body

        top = tk.Frame(body, bg=SURFACE)
        top.pack(fill="x")
        tk.Label(
            top, textvariable=self.status_var, bg=PRIMARY_SOFT, fg=PRIMARY_DARK,
            font=("Microsoft YaHei UI", 10, "bold"), padx=12, pady=8, anchor="w",
        ).pack(side="left", fill="x", expand=True)
        tk.Checkbutton(
            top, text="显示密钥", variable=self.show_vars_var, command=self._toggle_show,
            bg=SURFACE, fg=TEXT_SECONDARY, activebackground=SURFACE,
            selectcolor=SURFACE, highlightthickness=0, bd=0,
            font=("Microsoft YaHei UI", 9), cursor="hand2",
        ).pack(side="right", padx=(10, 0))

        self._add_channel(
            body, "Bark（iPhone 推荐）", self.bark_var,
            "在 Bark App 复制你的推送地址（形如 https://api.day.app/你的Key），支持自建服务地址。",
        )
        self._add_channel(
            body, "Server酱（微信推送）", self.serverchan_var,
            "在 sct.ftqq.com 微信扫码登录后复制 SendKey（通常以 SCT 开头）。",
        )
        self._add_channel(
            body, "企业微信机器人（可选）", self.wecom_var,
            "企业微信群聊 → 添加群机器人 → 复制 Webhook 地址。",
        )

        tk.Label(
            body,
            text="保存后：下单成功会立刻推送订单号、车次、乘车人，并在 10 / 20 / 25 分钟提醒付款。\n"
                 "电脑关闭期间无法推送；未到期的付款提醒会在下次打开程序时恢复（需在到期前重新打开）。\n"
                 "密钥仅保存在本机 config.yaml；不要分享配置文件或截图。",
            bg=SURFACE, fg=MUTED, justify="left", anchor="w", wraplength=800,
            font=("Microsoft YaHei UI", 9),
        ).pack(anchor="w", fill="x", pady=(12, 0))

        actions = tk.Frame(body, bg=SURFACE)
        actions.pack(fill="x", pady=(16, 0))
        ttk.Button(
            actions, text="取消", command=self.destroy, style="Ghost.TButton",
        ).pack(side="right")
        self.save_btn = ttk.Button(
            actions, text="仅保存", command=lambda: self._save(False), style="Soft.TButton",
        )
        self.save_btn.pack(side="right", padx=(0, 8))
        self.test_btn = ttk.Button(
            actions, text="保存并发送测试通知", command=lambda: self._save(True),
            style="Accent.TButton",
        )
        self.test_btn.pack(side="right", padx=(0, 8))

        self.bind("<Escape>", lambda event: self.destroy())
        self.update_idletasks()
        req_w = max(880, self.winfo_reqwidth())
        req_h = max(560, self.winfo_reqheight())
        screen_w = self.winfo_screenwidth()
        screen_h = self.winfo_screenheight()
        win_w = min(req_w, max(760, screen_w - 40))
        win_h = min(req_h, max(520, screen_h - 80))
        try:
            x = app.winfo_rootx() + max(20, (app.winfo_width() - win_w) // 2)
            y = app.winfo_rooty() + max(20, (app.winfo_height() - win_h) // 2)
        except Exception:
            x = max(0, (screen_w - win_w) // 2)
            y = max(0, (screen_h - win_h) // 2)
        x = max(0, min(int(x), max(0, screen_w - win_w)))
        y = max(0, min(int(y), max(0, screen_h - win_h)))
        self.geometry("%dx%d+%d+%d" % (win_w, win_h, x, y))
        self.minsize(min(760, win_w), min(500, win_h))
        self.grab_set()

    def _add_channel(self, parent, title: str, variable: tk.StringVar, hint: str):
        section = tk.Frame(parent, bg=SURFACE)
        section.pack(fill="x", pady=(12, 0))
        tk.Label(
            section, text=title, bg=SURFACE, fg=TEXT,
            font=("Microsoft YaHei UI", 10, "bold"),
        ).pack(anchor="w")
        entry = ttk.Entry(section, textvariable=variable, show="•", font=("Consolas", 9))
        entry.pack(fill="x", pady=(4, 2))
        self._secret_entries.append(entry)
        tk.Label(
            section, text=hint, bg=SURFACE, fg=MUTED, wraplength=800,
            justify="left", anchor="w", font=("Microsoft YaHei UI", 8),
        ).pack(anchor="w")

    def _toggle_show(self):
        show = "" if self.show_vars_var.get() else "•"
        for entry in self._secret_entries:
            try:
                entry.configure(show=show)
            except tk.TclError:
                pass

    @staticmethod
    def _status_text(cfg) -> str:
        names = []
        if getattr(cfg, "bark_url", ""):
            names.append("Bark")
        if getattr(cfg, "serverchan_key", ""):
            names.append("Server酱")
        if getattr(cfg, "wecom_webhook", ""):
            names.append("企业微信")
        return ("当前已启用：" + "、".join(names)) if names else "当前未配置任何通知渠道（手机不会收到推送）"

    def _collect_config(self):
        raw = {
            "bark_url": self.bark_var.get().strip(),
            "serverchan_key": self.serverchan_var.get().strip(),
            "wecom_webhook": self.wecom_var.get().strip(),
        }
        try:
            return parse_notify(raw)
        except ConfigError as exc:
            raise ValueError(str(exc)) from exc

    def _save(self, send_test: bool = False):
        try:
            cfg = self._collect_config()
        except ValueError as exc:
            messagebox.showwarning("通知设置需调整", str(exc), parent=self)
            return
        try:
            import app as app_module
            save_notify_config(app_module.CONFIG_FILE, cfg)
            reconfigure = getattr(self.app.notifier, "reconfigure", None)
            if callable(reconfigure):
                reconfigure(cfg)
        except Exception as exc:
            messagebox.showerror("保存通知设置失败", redact_text(str(exc)), parent=self)
            return
        self.status_var.set("已保存：" + self._status_text(cfg))
        self.app.log("通知设置已保存：" + self._status_text(cfg))
        if not send_test:
            return
        if not cfg.enabled:
            messagebox.showinfo(
                "通知设置",
                "尚未填写任何通知渠道；请至少填写 Bark、Server酱或企业微信之一，再发送测试通知。",
                parent=self,
            )
            return
        self.status_var.set("正在发送测试通知，请稍候 ...")
        try:
            self.test_btn.configure(state="disabled")
        except tk.TclError:
            pass
        threading.Thread(
            target=self._test_worker, args=(cfg,),
            name="ticket-notify-test", daemon=True,
        ).start()

    def _test_worker(self, cfg):
        failures = send_all_sync(
            cfg, "12306 通知测试",
            "这是一条来自 12306 抢票工具的测试通知。\n"
            "若你在手机收到这条消息，说明下单成功通知可以正常送达。",
        )
        try:
            self.app.events.put(("notify_test_done", (failures,)))
        except Exception:
            pass

    def on_test_done(self, failures):
        try:
            self.test_btn.configure(state="normal")
        except tk.TclError:
            pass
        if failures:
            self.status_var.set("测试完成，但以下渠道发送失败：" + "、".join(failures))
            messagebox.showwarning(
                "通知测试未全部成功",
                "以下渠道发送失败：%s\n请检查 Key/URL 是否正确、网络是否可用。"
                % "、".join(failures),
                parent=self,
            )
        else:
            self.status_var.set("测试通知已发送，请检查手机通知")
            messagebox.showinfo(
                "通知测试已发送",
                "测试通知已发送，请检查手机是否收到。\n若未收到，请检查手机通知权限或 Bark/Server酱配置。",
                parent=self,
            )

    def destroy(self):
        if getattr(self.app, "_notify_dialog", None) is self:
            self.app._notify_dialog = None
        super().destroy()
