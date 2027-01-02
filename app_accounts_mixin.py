# -*- coding: utf-8 -*-
"""App 的账号/登录/保活/通知设置方法（从 app.py 拆出的 AccountMixin，保持原有行为）。"""
from __future__ import annotations

import datetime
import re
import threading
import time
import tkinter as tk
import webbrowser
from tkinter import messagebox, simpledialog, ttk
from urllib.parse import quote

from app_helpers import _target_binding_summary
from app_preferences import LOGIN_KEEPALIVE_INTERVAL_MS, TICKET_OPTIONS
from background_tasks import HEARTBEAT_GRACE_MS, account_budget_ms, route_budget_ms
from candidate_plan_dialog import CandidatePlanDialog
from candidate_checkup import ReadonlyCheckCancelled, run_readonly_check
from credentials import list_accounts, quarantine_duplicate_accounts, safe_account_name
from domain import MODE_WATCH
from errors import AuthExpired
from logging_utils import redact_text
from profile_config import IS_PUBLIC
from login_qr import resolve_account_identity
from order_review_dialog import OrderReviewDialog
from station import code_of
from ui_dialogs import AccountManagerDialog, NotifySettingsDialog, QrDialog
from ui_kit import (
    AMBER_DARK, AMBER_SOFT, BORDER, GREEN_DARK, GREEN_SOFT, MUTED, PRIMARY_DARK,
    PRIMARY_SOFT, RED_DARK, RED_SOFT, ROW_BG, SURFACE, TEXT, TEXT_SECONDARY,
)

KEEPALIVE_OK_LOG_INTERVAL_SECONDS = 6 * 3600


class AccountMixin:

    @staticmethod
    def _first_station_name(text: str) -> str:
        value = str(text or "").strip()
        parts = [p.strip() for p in re.split(r"[,，、;；/|\s]+", value) if p.strip()]
        if len(parts) > 1:
            return parts[0]
        if re.search(r"[和或]", value):
            return re.split(r"[和或]", value)[0].strip()
        return value

    def open_official_waitlist(self):
        """打开 12306 官方查询页；无直接余票时由用户在官方页提交候补。"""
        from_var = getattr(self, "from_var", None)
        to_var = getattr(self, "to_var", None)
        date_var = getattr(self, "date_var", None)
        frm = self._first_station_name(from_var.get() if from_var is not None else "")
        to = self._first_station_name(to_var.get() if to_var is not None else "")
        date_text = str(date_var.get() if date_var is not None else "").strip()
        try:
            frm_code = code_of(frm, self.stations)
            to_code = code_of(to, self.stations)
        except Exception as exc:
            messagebox.showwarning("官方候补", "请先填写有效的出发站和到达站：%s" % redact_text(str(exc)), parent=self)
            return
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", date_text):
            messagebox.showwarning("官方候补", "请先填写有效的乘车日期（YYYY-MM-DD）。", parent=self)
            return
        url = (
            "https://kyfw.12306.cn/otn/leftTicket/init?linktypeid=dc"
            "&fs=%s,%s&ts=%s,%s&date=%s&flag=N,N,Y"
            % (quote(frm), frm_code, quote(to), to_code, date_text)
        )
        webbrowser.open(url)
        self.log("已打开 12306 官方查询页：%s→%s %s；无直接余票时请在官方页点击候补" % (frm, to, date_text))

    def open_candidate_plan(self):
        """展开当前站对×席别候选并执行开售前条件体检。"""
        try:
            target, _interval = self._collect(MODE_WATCH)
        except Exception as exc:
            messagebox.showwarning("候选组合 / 条件体检", "当前行程条件无法构建：%s" % redact_text(str(exc)), parent=self)
            return
        sale_cfg = getattr(self, "sale_cfg", {}) or {}
        CandidatePlanDialog(
            self, target,
            sale_date=str(sale_cfg.get("sale_date", "") or ""),
            sale_time=str(sale_cfg.get("sale_time", "") or ""),
            now=datetime.datetime.now(),
        )

    def start_candidate_checkup(self, dialog):
        """启动只读查询体检（后台线程，不进入下单链路）。"""
        chosen = self._chosen_accounts()
        if not chosen:
            messagebox.showwarning(
                "还没有可用账号",
                "请先点右上角「扫码登录」，登录并勾选一个账号后再进行只读查询体检。",
                parent=dialog,
            )
            return
        _account, cookie = chosen[0]
        target = dialog.target
        time_mode_var = getattr(self, "time_mode_var", None)
        time_mode = time_mode_var.get() if time_mode_var is not None else "exact"
        if self._task_registry.active_count("checkup") > 0:
            dialog.set_readonly_result({}, "上一次只读查询体检仍在后台收尾，请稍候再试")
            self.log("上一次只读查询体检仍在后台收尾，本次暂不发起新体检（避免线程堆积）")
            return
        self._candidate_checkup_dialog = dialog
        dialog.set_checking()
        self._candidate_checkup_generation = int(
            getattr(self, "_candidate_checkup_generation", 0) or 0
        ) + 1
        generation = self._candidate_checkup_generation
        task = self._task_registry.start("checkup", generation, label="只读查询体检")
        if task is None:
            dialog.set_readonly_result({}, "上一次只读查询体检仍在后台收尾，请稍候再试")
            self.log("只读查询体检并发已达上限，本次未发起")
            return
        self._candidate_checkup_task = task
        budget_ms = route_budget_ms(len(target.route_options()))
        self._candidate_checkup_budget_seconds = round(budget_ms / 1000.0, 1)

        def progress(text):
            self.events.put(("candidate_checkup_progress", (generation, text)))

        def worker():
            try:
                result = run_readonly_check(
                    target, cookie, time_mode=time_mode,
                    progress=progress, cancel_event=task.cancel_event,
                )
                if task.cancelled:
                    return
                self.events.put(("candidate_checkup_done", (dialog, result, "", generation)))
            except ReadonlyCheckCancelled:
                return
            except AuthExpired as exc:
                self.events.put(("candidate_checkup_done", (dialog, None, "登录态失效：" + redact_text(exc), generation)))
            except Exception as exc:
                self.events.put(("candidate_checkup_done", (dialog, None, "查询失败：" + redact_text(exc), generation)))
            finally:
                task.finish()
        threading.Thread(target=worker, name="ticket-candidate-checkup", daemon=True).start()
        self._arm_watchdog("_candidate_checkup_watchdog", budget_ms, self._candidate_checkup_timeout)

    def _on_candidate_checkup_progress(self, payload):
        generation, text = payload
        if generation != getattr(self, "_candidate_checkup_generation", None):
            return
        task = self.__dict__.get("_candidate_checkup_task")
        if task is not None and getattr(task, "generation", None) == generation:
            task.heartbeat(str(text))
            self._candidate_checkup_budget_seconds = round(HEARTBEAT_GRACE_MS / 1000.0, 1)
            self._arm_watchdog(
                "_candidate_checkup_watchdog", HEARTBEAT_GRACE_MS, self._candidate_checkup_timeout,
            )
        dialog = self.__dict__.get("_candidate_checkup_dialog")
        try:
            if dialog is not None and dialog.winfo_exists():
                dialog.set_checking("只读查询体检：%s" % text)
        except Exception:
            pass

    def _candidate_checkup_timeout(self):
        self._candidate_checkup_watchdog = None
        old_generation = int(getattr(self, "_candidate_checkup_generation", 0) or 0)
        self._task_registry.cancel("checkup", old_generation)
        self._candidate_checkup_task = None
        self._candidate_checkup_generation = int(
            getattr(self, "_candidate_checkup_generation", 0) or 0
        ) + 1
        seconds = getattr(self, "_candidate_checkup_budget_seconds", 30.0)
        dialog = getattr(self, "_candidate_checkup_dialog", None)
        try:
            if dialog is not None and dialog.winfo_exists():
                dialog.set_readonly_result(
                    {},
                    "只读查询体检超时（%g 秒），已解除界面等待；后台旧查询正在收尾，完成前暂不能重试" % seconds,
                )
        except Exception:
            pass
        self.log(
            "只读查询体检超时（%g 秒），已解除界面等待；已请求取消后台查询并关闭会话，旧结果将被忽略" % seconds
        )

    def _on_candidate_checkup_done(self, payload):
        dialog, result, error = payload[:3]
        generation = payload[3] if len(payload) > 3 else None
        if generation is not None and generation != getattr(self, "_candidate_checkup_generation", generation):
            return
        self._cancel_watchdog("_candidate_checkup_watchdog")
        self._candidate_checkup_task = None
        try:
            exists = dialog is not None and dialog.winfo_exists()
        except Exception:
            exists = False
        if exists:
            try:
                dialog.set_readonly_result(result or {}, error)
            except Exception as exc:
                self.log("更新只读查询体检界面失败：%s" % redact_text(str(exc)))
        if error:
            self.log("只读查询体检失败：%s" % error)
        elif result:
            self.log(
                "只读查询体检完成：站对 %d 个，去重车次 %d，可购 %d，可候补 %d"
                % (
                    int(result.get("route_requests", 0) or 0),
                    int(result.get("unique_rows", 0) or 0),
                    int(result.get("direct_matches", 0) or 0),
                    int(result.get("waitlist_matches", 0) or 0),
                )
            )

    def open_order_review(self):
        dialog = getattr(self, "_order_review_dialog", None)
        if dialog is not None and dialog.winfo_exists():
            dialog.lift()
            dialog.focus_set()
            dialog._records = dialog._load_records(None)
            dialog._build_body()
            return
        self._order_review_dialog = OrderReviewDialog(self, self.journal)

    def _sync_login_chip(self, *_args):
        if not hasattr(self, "account_chip"):
            return
        text = self.login_var.get()
        if "无账号" in text or "未添加" in text:
            label, background, foreground = "未登录 · 先扫码", AMBER_SOFT, AMBER_DARK
        elif "个账号有效" in text:
            match = re.search(r"(\d+)\s*/\s*(\d+)", text)
            if match:
                valid, total = int(match.group(1)), int(match.group(2))
                if valid > 0:
                    label = "已登录 %d/%d" % (valid, total)
                    background, foreground = GREEN_SOFT, GREEN_DARK
                else:
                    label, background, foreground = "登录已失效", RED_SOFT, RED_DARK
            else:
                label, background, foreground = text.replace("登录态：", ""), "#F1F5F9", TEXT_SECONDARY
        elif "未检查" in text:
            label, background, foreground = "账号未检查", "#F1F5F9", TEXT_SECONDARY
        else:
            label = text.replace("登录态：", "")
            background, foreground = PRIMARY_SOFT, PRIMARY_DARK
        self.account_chip_var.set(label)
        self.account_chip.configure(bg=background, fg=foreground)

    def _render_contacts(self, names=None):
        if "people" not in getattr(self, "_built_pages", set()):
            self._pending_contact_names = list(names) if names is not None else None
            return
        for child in self.contact_inner.winfo_children():
            child.destroy()
        if names is None:
            names = list(self.contact_vars)
        if not names:
            empty = tk.Frame(self.contact_inner, bg=SURFACE)
            empty.grid(row=0, column=0, sticky="ew", pady=26)
            tk.Label(
                empty, text="还没有加载联系人", bg=SURFACE, fg=TEXT,
                font=("Microsoft YaHei UI", 11, "bold"),
            ).pack()
            tk.Label(
                empty,
                text="点右上角「检查登录」。登录有效后，12306 账号里的乘车人会显示在这里。",
                bg=SURFACE, fg=MUTED, font=("Microsoft YaHei UI", 9),
                wraplength=430, justify="center",
            ).pack(pady=(5, 0))
            self.contact_canvas.yview_moveto(0)
            return
        old_selected = {name: var.get() for name, var in self.contact_vars.items()}
        old_types = {name: var.get() for name, var in self.contact_ticket_vars.items()}
        self.contact_vars = {}
        self.contact_ticket_vars = {}
        for row, name in enumerate(names):
            selected = tk.BooleanVar(value=old_selected.get(name, row == 0))
            type_var = tk.StringVar(value=old_types.get(name, "成人票"))
            self.contact_vars[name] = selected
            self.contact_ticket_vars[name] = type_var
            item = tk.Frame(
                self.contact_inner, bg=ROW_BG, highlightbackground=BORDER, highlightthickness=1,
            )
            item.grid(row=row, column=0, sticky="ew", pady=3, padx=2)
            content = tk.Frame(item, bg=ROW_BG)
            content.pack(fill="x", padx=12, pady=7)
            ttk.Checkbutton(
                content, text=name, variable=selected, style="Row.TCheckbutton",
            ).pack(side="left")
            ttk.Combobox(
                content, textvariable=type_var, values=TICKET_OPTIONS,
                state="readonly", width=13,
            ).pack(side="right")
            ttk.Label(content, text="票种", style="RowMuted.TLabel").pack(side="right", padx=(6, 4))
        self.contact_inner.columnconfigure(0, weight=1)
        self.contact_canvas.yview_moveto(0)

    def refresh_accounts(self):
        self.accounts = list_accounts()
        self.account_cookies = dict(self.accounts)
        for name in list(self.account_targets):
            if name not in self.account_cookies:
                self.account_targets.pop(name, None)
        for name, _ in self.accounts:
            self.account_vars.setdefault(name, tk.BooleanVar(value=True))
        for name in list(self.account_vars):
            if name not in self.account_cookies:
                self.account_vars.pop(name, None)
        for name in list(self.account_status):
            if name not in self.account_cookies:
                self.account_status.pop(name, None)
        for name in list(self.account_contacts):
            if name not in self.account_cookies:
                self.account_contacts.pop(name, None)

    def _render_accounts(self):
        if "accounts" not in getattr(self, "_built_pages", set()):
            return
        for child in self.account_inner.winfo_children():
            child.destroy()
        self.account_btns = {}
        if not self.accounts:
            empty = tk.Frame(self.account_inner, bg=SURFACE)
            empty.pack(pady=26)
            tk.Label(
                empty, text="还没有登录账号", bg=SURFACE, fg=TEXT,
                font=("Microsoft YaHei UI", 12, "bold"),
            ).pack()
            tk.Label(
                empty,
                text="先点右上角「扫码登录」，用 12306 App 扫码并确认；登录成功后会自动检查登录状态。",
                bg=SURFACE, fg=MUTED, font=("Microsoft YaHei UI", 9),
                wraplength=440, justify="center",
            ).pack(pady=(5, 12))
            ttk.Button(
                empty, text="立即扫码登录", command=self.open_qr_dialog, style="Accent.TButton",
            ).pack()
            return
        status_colors = {
            "有效": (GREEN_SOFT, GREEN_DARK),
            "失效": (RED_SOFT, RED_DARK),
            "检查失败": (RED_SOFT, RED_DARK),
        }
        for name, _ in self.accounts:
            status = self.account_status.get(name, "未检查")
            var = self.account_vars.setdefault(name, tk.BooleanVar(value=True))
            row = tk.Frame(
                self.account_inner, bg=ROW_BG, highlightbackground=BORDER, highlightthickness=1,
            )
            row.pack(fill="x", pady=4)
            content = tk.Frame(row, bg=ROW_BG)
            content.pack(fill="x", padx=12, pady=9)
            actions = tk.Frame(content, bg=ROW_BG)
            actions.pack(side="right", padx=(10, 0))
            info = tk.Frame(content, bg=ROW_BG)
            info.pack(side="left", fill="x", expand=True)
            top_line = tk.Frame(info, bg=ROW_BG)
            top_line.pack(anchor="w", fill="x")
            btn = ttk.Checkbutton(
                top_line, text=name, variable=var, style="Account.TCheckbutton",
            )
            btn.pack(side="left")
            self.account_btns[name] = btn
            badge_bg, badge_fg = status_colors.get(status, ("#F1F5F9", MUTED))
            tk.Label(
                top_line, text=status, bg=badge_bg, fg=badge_fg,
                font=("Microsoft YaHei UI", 8, "bold"), padx=8, pady=2,
            ).pack(side="left", padx=(8, 0))
            bound = self.account_targets.get(name)
            if bound is not None:
                tk.Label(
                    info, text="独立行程：" + _target_binding_summary(bound),
                    bg=ROW_BG, fg=MUTED, font=("Microsoft YaHei UI", 9),
                    anchor="w", justify="left", wraplength=470,
                ).pack(anchor="w", padx=(24, 0), pady=(4, 0))
                ttk.Button(
                    actions, text="载入", style="Small.TButton",
                    command=lambda account=name: self.load_account_target(account),
                ).pack(side="left", padx=(4, 0))
                ttk.Button(
                    actions, text="重新绑定当前", style="Small.TButton",
                    command=lambda account=name: self.bind_current_target(account),
                ).pack(side="left", padx=(4, 0))
                ttk.Button(
                    actions, text="解除绑定", style="SmallDanger.TButton",
                    command=lambda account=name: self.unbind_account_target(account),
                ).pack(side="left", padx=(4, 0))
            else:
                tk.Label(
                    info, text="使用主界面当前行程（未单独绑定）",
                    bg=ROW_BG, fg=MUTED, font=("Microsoft YaHei UI", 9), anchor="w",
                ).pack(anchor="w", padx=(24, 0), pady=(4, 0))
                ttk.Button(
                    actions, text="绑定当前行程", style="SmallAccent.TButton",
                    command=lambda account=name: self.bind_current_target(account),
                ).pack(side="left")
            # 已保存账号的快捷扫码入口：直接用该账号的本地名称进入扫码流程，不再弹输入框重输账号名
            # （失效账号显示为「重新登录」）。与「绑定当前行程」等按钮放在同一个 actions 行里，
            # 避免一个在 top_line 顶部、一个在右侧 actions 居中导致的高低不齐。
            ttk.Button(
                actions,
                text="重新登录" if status == "失效" else "扫码登录",
                style="SmallAccent.TButton" if status == "失效" else "Small.TButton",
                command=lambda account=name: self.open_qr_dialog(account),
            ).pack(side="left", padx=(4, 0))

    def open_qr_dialog(self, account_name: str | None = None):
        """打开扫码登录窗口。

        传入 ``account_name``（已保存账号的快捷「扫码登录 / 重新登录」按钮）时直接沿用
        该账号的本地名称，不再弹输入框；不传时走「新增账号」流程，仍要求输入账号名。
        """
        if self._is_busy():
            messagebox.showinfo("提示", "请先等待当前任务、预览或登录检查结束", parent=self)
            return
        if self._qr_dialog is not None and self._qr_dialog.winfo_exists():
            self._qr_dialog.lift()
            return
        if account_name and str(account_name).strip():
            clean = safe_account_name(str(account_name).strip())
        else:
            default = "账号%d" % (len(self.accounts) + 1)
            name = simpledialog.askstring(
                "扫码登录", "给这个本地账号起个名字\n（每个 12306 账号只能绑定一个本地账号）",
                initialvalue=default, parent=self,
            )
            if not name or not name.strip():
                return
            clean = safe_account_name(name.strip())
        self.log("打开扫码登录窗口：%s" % clean)
        self._qr_dialog = QrDialog(self, clean)

    def on_qr_success(self, name: str):
        self.refresh_accounts()
        self._update_controls()
        self._render_accounts()
        self.log("账号「%s」已保存，开始检查登录态 ..." % name)
        self.check_login()

    def on_accounts_changed(self):
        self.refresh_accounts()
        self._update_controls()
        self._render_accounts()

    def open_account_manager(self):
        if self._is_busy():
            messagebox.showinfo("提示", "请先等待当前任务、预览或登录检查结束", parent=self)
            return
        if self._account_dialog is not None and self._account_dialog.winfo_exists():
            self._account_dialog.lift()
            return
        self._account_dialog = AccountManagerDialog(self)

    def open_notify_settings(self):
        dialog = getattr(self, "_notify_dialog", None)
        if dialog is not None and dialog.winfo_exists():
            dialog.lift()
            dialog.focus_set()
            return
        self._notify_dialog = NotifySettingsDialog(self)

    def _on_notify_test_done(self, payload):
        failures = list(payload[0] or []) if payload else []
        dialog = getattr(self, "_notify_dialog", None)
        if dialog is not None and dialog.winfo_exists():
            dialog.on_test_done(failures)
        if failures:
            self.log("通知测试：部分渠道失败（%s），请检查配置或凭据" % "、".join(failures))
        else:
            self.log("通知测试已发送，请检查手机是否收到测试消息")

    def check_login(self):
        if self._is_busy() and not self._checking_login:
            return
        if self._checking_login or self.__dict__.get("_keepalive_running", False):
            return
        if not self.account_cookies:
            self.log("没有账号 Cookie，请先点「扫码登录」")
            self.login_var.set("登录态：无账号")
            return
        if self._task_registry.active_count("login_check") > 0:
            self.log("上一次登录检查仍在后台收尾，本次暂不发起新检查（避免线程堆积）")
            self.state_var.set("上一次登录检查仍在后台收尾，请稍候再试")
            return
        self._checking_login = True
        self._login_check_generation = int(getattr(self, "_login_check_generation", 0) or 0) + 1
        generation = self._login_check_generation
        task = self._task_registry.start("login_check", generation, label="登录检查")
        if task is None:
            self._checking_login = False
            self.log("登录检查并发已达上限，本次未发起")
            self.state_var.set("上一次登录检查仍在后台收尾，请稍候再试")
            return
        self._login_check_task = task
        budget_ms = account_budget_ms(len(self.account_cookies))
        self._login_check_budget_seconds = round(budget_ms / 1000.0, 1)
        self._update_controls()
        self.state_var.set("正在检查账号登录态与联系人 ...")
        self.log("开始检查 %d 个账号的登录态 ..." % len(self.account_cookies))
        accounts = list(self.account_cookies.items())
        threading.Thread(
            target=self._check_login_worker, args=(accounts, generation, task),
            name="ticket-login-check", daemon=True,
        ).start()
        self._arm_watchdog("_login_check_watchdog", budget_ms, self._login_check_timeout)

    def _arm_watchdog(self, attr, delay, callback):
        try:
            old = getattr(self, attr, None)
            if old is not None:
                self.after_cancel(old)
            setattr(self, attr, self.after(delay, callback))
        except tk.TclError:
            setattr(self, attr, None)

    def _cancel_watchdog(self, attr):
        try:
            job = getattr(self, attr, None)
            if job is not None:
                self.after_cancel(job)
        except tk.TclError:
            pass
        setattr(self, attr, None)

    def _login_check_timeout(self):
        self._login_check_watchdog = None
        if not getattr(self, "_checking_login", False):
            return
        self._checking_login = False
        old_generation = int(getattr(self, "_login_check_generation", 0) or 0)
        self._task_registry.cancel("login_check", old_generation)
        self._login_check_task = None
        self._login_check_generation = old_generation + 1
        seconds = getattr(self, "_login_check_budget_seconds", 30.0)
        self._update_controls()
        self.state_var.set(
            "检查登录超时（%g 秒），已解除界面等待；后台旧检查正在收尾，完成前暂不能重试" % seconds
        )
        self.log(
            "检查登录超时（%g 秒），已解除界面等待；已请求取消后台旧检查，旧结果将被忽略" % seconds
        )

    def _check_login_worker(self, accounts, generation=None, task=None):
        statuses: dict[str, str] = {}
        contacts_by_account: dict[str, list[str]] = {}
        names_union: list[str] = []
        ok = 0
        try:
            for name, cookie in accounts:
                if task is not None and task.cancelled:
                    return
                try:
                    logged, names, cookie_refreshed = self._verify_and_persist_account(name, cookie)
                except AuthExpired:
                    logged, names, cookie_refreshed = False, [], False
                except Exception as exc:
                    self.log("检查失败：%s" % redact_text(exc), account=name)
                    statuses[name] = "检查失败"
                    contacts_by_account[name] = []
                    continue
                statuses[name] = "有效" if logged else "失效"
                contacts_by_account[name] = list(names) if logged else []
                if logged:
                    ok += 1
                    for contact_name in names:
                        if contact_name not in names_union:
                            names_union.append(contact_name)
                    self.log("登录有效，联系人 %d 人" % len(names), account=name)
                    if cookie_refreshed:
                        self.log("登录票据已刷新并保存", account=name)
                    try:
                        resolve_account_identity(name, cookie)
                    except Exception as exc:
                        self.log("暂时无法确认 12306 账号唯一标识：%s" % redact_text(exc), account=name)
                else:
                    self.log("登录态失效，请扫码登录覆盖 Cookie", account=name)
        finally:
            if task is not None:
                task.finish()
        if task is not None and task.cancelled:
            return
        valid_names = {name for name, status in statuses.items() if status == "有效"}
        archived = []
        try:
            archived = quarantine_duplicate_accounts(valid_names)
        except Exception as exc:
            self.log("整理重复本地账号失败：%s" % redact_text(exc))
        for duplicate_name, kept_name, backup_dir in archived:
            old_status = statuses.pop(duplicate_name, None)
            contacts_by_account.pop(duplicate_name, None)
            if old_status == "有效":
                ok = max(0, ok - 1)
            self.log(
                "发现同一个 12306 账号被保存了多次：保留「%s」，重复本地账号「%s」已移入备份 %s"
                % (kept_name, duplicate_name, backup_dir)
            )
        self.events.put((
            "login_check_done",
            (statuses, names_union, ok, len(statuses), len(archived), contacts_by_account, generation),
        ))

    def _on_login_check_done(self, payload):
        generation = payload[6] if len(payload) > 6 else None
        if generation is not None and generation != getattr(self, "_login_check_generation", generation):
            return
        self._cancel_watchdog("_login_check_watchdog")
        self._login_check_task = None
        statuses, names_union, ok, total = payload[:4]
        archived_count = payload[4] if len(payload) > 4 else 0
        if len(payload) > 5 and isinstance(payload[5], dict):
            self.account_contacts = {
                name: list(names) for name, names in payload[5].items()
                if name in self.account_cookies
            }
        self.refresh_accounts()
        self.account_status.update(statuses)
        self._render_accounts()
        self._render_contacts(names_union)
        self.login_var.set("登录态：%d/%d 个账号有效" % (ok, total))
        if archived_count:
            self.state_var.set(
                "登录检查完成；已归档 %d 个重复本地账号，可在「席别与乘车人」中逐人选择票种"
                % archived_count
            )
        else:
            self.state_var.set("登录检查完成，可在「席别与乘车人」中逐人选择票种")
        self._checking_login = False
        self._update_controls()
        if self._close_when_done and not self._running:
            self._shutdown()

    def _login_keepalive_tick(self):
        if not self._presale_keepalive_enabled():
            # 选项关闭时不探活，但保留定时器以便用户之后勾选开启。
            try:
                self._keepalive_after_id = self.after(
                    LOGIN_KEEPALIVE_INTERVAL_MS, self._login_keepalive_tick,
                )
            except tk.TclError:
                pass
            return
        if self._shutdown_done:
            return
        try:
            self._keepalive_after_id = self.after(
                LOGIN_KEEPALIVE_INTERVAL_MS, self._login_keepalive_tick,
            )
        except tk.TclError:
            return
        if (
            self._checking_login or self._keepalive_running
            or self._running or self._previewing or self._qr_dialog is not None
        ):
            return
        if not self.account_cookies:
            return
        if self._task_registry.active_count("keepalive") > 0:
            return
        self._keepalive_running = True
        self._keepalive_generation = int(getattr(self, "_keepalive_generation", 0) or 0) + 1
        generation = self._keepalive_generation
        task = self._task_registry.start("keepalive", generation, label="登录保活")
        if task is None:
            self._keepalive_running = False
            return
        self._keepalive_task = task
        budget_ms = account_budget_ms(len(self.account_cookies))
        self._keepalive_budget_seconds = round(budget_ms / 1000.0, 1)
        accounts = list(self.account_cookies.items())
        threading.Thread(
            target=self._keepalive_worker, args=(accounts, generation, task),
            name="ticket-login-keepalive", daemon=True,
        ).start()
        self._arm_watchdog("_keepalive_watchdog", budget_ms, self._keepalive_timeout)

    def _keepalive_timeout(self):
        self._keepalive_watchdog = None
        if not getattr(self, "_keepalive_running", False):
            return
        self._keepalive_running = False
        old_generation = int(getattr(self, "_keepalive_generation", 0) or 0)
        self._task_registry.cancel("keepalive", old_generation)
        self._keepalive_task = None
        self._keepalive_generation = old_generation + 1
        seconds = getattr(self, "_keepalive_budget_seconds", 30.0)
        self.log(
            "登录保活超时（%g 秒），已解除等待；已请求取消后台旧保活，旧结果将被忽略" % seconds
        )

    def _keepalive_worker(self, accounts, generation=None, task=None):
        statuses = {}
        ok = 0
        refreshed = 0
        try:
            for name, cookie in accounts:
                if task is not None and task.cancelled:
                    return
                try:
                    logged, _names, changed = self._verify_and_persist_account(name, cookie)
                except Exception as exc:
                    statuses[name] = "检查失败"
                    self.log("登录保活检查失败：%s" % redact_text(exc), account=name)
                    continue
                statuses[name] = "有效" if logged else "失效"
                if logged:
                    ok += 1
                if changed:
                    refreshed += 1
        finally:
            if task is not None:
                task.finish()
        if task is not None and task.cancelled:
            return
        self.events.put((
            "keepalive_done", (statuses, ok, len(accounts), refreshed, generation),
        ))

    def _on_keepalive_done(self, payload):
        generation = payload[4] if len(payload) > 4 else None
        if generation is not None and generation != getattr(self, "_keepalive_generation", generation):
            return
        self._cancel_watchdog("_keepalive_watchdog")
        self._keepalive_task = None
        statuses, ok, total, refreshed = payload[:4]
        previous = dict(self.account_status)
        newly_invalid = [
            name for name, status in statuses.items()
            if status == "失效" and previous.get(name) != "失效"
        ]
        recovered = [
            name for name, status in statuses.items()
            if status == "有效" and previous.get(name) == "失效"
        ]
        if refreshed:
            # 重新读取磁盘，让内存里的 account_cookies 立即用上刚保存的新票据。
            self.refresh_accounts()
        self.account_status.update(statuses)
        self._render_accounts()
        self.login_var.set("登录态：%d/%d 个账号有效（已保活）" % (ok, total))
        if newly_invalid:
            # 登录失效只在状态变为失效时提醒一次；之后每 15 分钟的保活静默执行，
            # 等用户重新登录或登录态恢复有效时再记录，避免日志反复刷同一条提示。
            self.log(
                "登录保活发现登录态失效：%s；请扫码登录覆盖 Cookie（恢复前不再重复提示）"
                % "、".join(newly_invalid)
            )
        elif recovered:
            self.log("登录保活：%s 登录态已恢复有效" % "、".join(recovered))
        elif total > 0 and ok >= total:
            # 健康路径（含每 15 分钟自动刷新票据）静默执行，避免每轮两行"一切正常"刷屏；
            # 每 6 小时最多汇总一条正常日志，证明保活仍在工作。
            moment = time.time()
            last_ok_log = float(getattr(self, "_keepalive_ok_logged_at", 0.0) or 0.0)
            if moment - last_ok_log >= KEEPALIVE_OK_LOG_INTERVAL_SECONDS:
                self._keepalive_ok_logged_at = moment
                self.log(
                    "登录保活正常：%d/%d 个账号有效（健康状态每 6 小时汇总一次；失效/恢复/失败时单独提示）"
                    % (ok, total)
                )
        if newly_invalid:
            try:
                self.notifier.send(
                    "12306 登录态失效",
                    "登录保活发现以下账号已失效：%s\n请尽快重新扫码登录，否则无法继续自动查票/下单。"
                    % "、".join(newly_invalid),
                )
            except Exception:
                pass
        self._keepalive_running = False
        self._update_controls()
