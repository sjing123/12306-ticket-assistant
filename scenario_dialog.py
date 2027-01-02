# -*- coding: utf-8 -*-
"""场景方案库弹窗：保存/载入命名行程方案（回家/返校/假期）并设置开售前自动待命。"""
from __future__ import annotations

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from scenario_store import (
    PRESET_NAMES, export_scenarios_to_file, import_scenarios_from_file,
    save_scenarios, scenario_sale_datetime,
)
from profile_config import IS_PUBLIC
from ui_dialogs import TimePicker
from ui_kit import (
    BG, Card, DialogHeader, MUTED, PRIMARY_DARK, ROW_BG, SURFACE, TEXT, TEXT_SECONDARY,
)


def _pacing_summary(snapshot: dict) -> str:
    """方案快照里的开售节奏摘要（供方案库列表显示，便于确认迁移后的默认值）。"""
    mode = "极速开售" if snapshot.get("turbo_sale") is True else "标准"
    parts = []
    for key, label in (("sale_window_seconds", "开售冲刺窗口"), ("sale_interval", "间隔")):
        raw = snapshot.get(key)
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            parts.append("%s %g 秒" % (label, float(raw)))
    detail = "（%s）" % "，".join(parts) if parts else ""
    return "节奏：%s%s" % (mode, detail)


class ScenarioDialog(tk.Toplevel):
    def __init__(self, app):
        super().__init__(app)
        self.app = app
        self.observe_available = not IS_PUBLIC
        self.title("场景方案库")
        self.configure(bg=BG)
        self.transient(app)
        self.geometry("860x600")
        self.minsize(780, 520)
        DialogHeader(
            self, "场景方案库",
            "把常用行程存成「回家 / 返校 / 假期」；开售前几分钟自动载入并待命（程序需保持运行，可最小化到托盘）",
        ).pack(fill="x")
        card = Card(self, padding=(18, 14))
        card.pack(fill="both", expand=True, padx=16, pady=14)
        body = card.body
        body.grid_columnconfigure(1, weight=1)
        body.grid_rowconfigure(0, weight=1)

        left = tk.Frame(body, bg=SURFACE)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 14))
        tk.Label(left, text="已保存方案", bg=SURFACE, fg=TEXT,
                 font=("Microsoft YaHei UI", 10, "bold")).pack(anchor="w")
        self.name_list = tk.Listbox(
            left, height=12, width=20, exportselection=False, activestyle="none",
            font=("Microsoft YaHei UI", 11), selectbackground="#DBEAFE",
            selectforeground=TEXT, relief="flat", highlightthickness=1,
            highlightbackground="#CBD5E1", highlightcolor=PRIMARY_DARK, bd=0,
            bg=ROW_BG, fg=TEXT,
        )
        self.name_list.pack(fill="both", expand=True, pady=(6, 8))
        self.name_list.bind("<<ListboxSelect>>", self._on_select)

        right = tk.Frame(body, bg=SURFACE)
        right.grid(row=0, column=1, sticky="nsew")
        tk.Label(right, text="方案名称（可点下面快捷名）", bg=SURFACE, fg=TEXT_SECONDARY,
                 font=("Microsoft YaHei UI", 9, "bold")).pack(anchor="w")
        name_row = tk.Frame(right, bg=SURFACE)
        name_row.pack(fill="x", pady=(4, 0))
        self.name_var = tk.StringVar(value="")
        ttk.Entry(name_row, textvariable=self.name_var).pack(side="left", fill="x", expand=True)
        for preset in PRESET_NAMES:
            ttk.Button(
                name_row, text=preset, style="Small.TButton",
                command=lambda value=preset: self._use_preset(value),
            ).pack(side="left", padx=(4, 0))

        sale_row = tk.Frame(right, bg=SURFACE)
        sale_row.pack(fill="x", pady=(12, 0))
        left_sale = tk.Frame(sale_row, bg=SURFACE)
        left_sale.pack(side="left", fill="x", expand=True)
        tk.Label(left_sale, text="开售时间（HH:MM，出发站起售时间）", bg=SURFACE, fg=TEXT_SECONDARY,
                 font=("Microsoft YaHei UI", 9, "bold")).pack(anchor="w")
        self.sale_time_var = tk.StringVar(value=str(self.app.sale_cfg.get("sale_time", "08:00") or "08:00"))
        # 点击下拉选择小时/分钟，避免手输格式错误；仍写入 HH:MM 字符串变量。
        self.sale_time_picker = TimePicker(left_sale, self.sale_time_var)
        self.sale_time_picker.pack(anchor="w", pady=(4, 0))
        right_sale = tk.Frame(sale_row, bg=SURFACE)
        right_sale.pack(side="left", fill="x", expand=True, padx=(14, 0))
        tk.Label(right_sale, text="开售日期（可留空：按预售期自动推算）", bg=SURFACE, fg=TEXT_SECONDARY,
                 font=("Microsoft YaHei UI", 9, "bold")).pack(anchor="w")
        self.sale_date_var = tk.StringVar(value=str(self.app.sale_cfg.get("sale_date", "") or ""))
        ttk.Entry(right_sale, textvariable=self.sale_date_var, width=14).pack(anchor="w", pady=(4, 0))

        options = tk.Frame(right, bg=SURFACE)
        options.pack(fill="x", pady=(12, 0))
        self.auto_var = tk.BooleanVar(value=False)
        self.observe_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            options, text="预约自动开始（到开售前 N 分钟自动载入本方案并开始抢票）",
            variable=self.auto_var, command=self._update_hint,
        ).pack(anchor="w")
        opt_row = tk.Frame(options, bg=SURFACE)
        opt_row.pack(fill="x", pady=(6, 0))
        tk.Label(opt_row, text="提前（分钟）", bg=SURFACE, fg=TEXT_SECONDARY,
                 font=("Microsoft YaHei UI", 9, "bold")).pack(side="left")
        self.lead_var = tk.StringVar(value="3")
        ttk.Spinbox(opt_row, from_=1, to=60, textvariable=self.lead_var, width=5,
                    command=self._update_hint).pack(side="left", padx=(6, 16))
        if self.observe_available:
            self.observe_check = ttk.Checkbutton(
                opt_row, text="到点只读观测（不下单）", variable=self.observe_var,
            )
            self.observe_check.pack(side="left")

        self.hint_var = tk.StringVar(value="")
        tk.Label(right, textvariable=self.hint_var, bg=SURFACE, fg=PRIMARY_DARK,
                 justify="left", anchor="w", wraplength=470,
                 font=("Microsoft YaHei UI", 9, "bold")).pack(fill="x", pady=(12, 6))
        self.detail_var = tk.StringVar(value="")
        tk.Label(right, textvariable=self.detail_var, bg=SURFACE, fg=MUTED,
                 justify="left", anchor="w", wraplength=470,
                 font=("Microsoft YaHei UI", 9)).pack(fill="x", pady=(0, 8))

        buttons = tk.Frame(right, bg=SURFACE)
        buttons.pack(fill="x", pady=(8, 0))
        ttk.Button(buttons, text="保存当前为方案", style="Accent.TButton",
                   command=self._save).pack(side="left", padx=(0, 6))
        ttk.Button(buttons, text="载入所选方案", style="Soft.TButton",
                   command=self._load_selected).pack(side="left", padx=(0, 6))
        ttk.Button(buttons, text="删除所选", style="SmallDanger.TButton",
                   command=self._delete_selected).pack(side="left")
        ttk.Button(buttons, text="导出方案", style="Small.TButton",
                   command=self._export_scenarios).pack(side="left", padx=(6, 0))
        ttk.Button(buttons, text="导入方案", style="Small.TButton",
                   command=self._import_scenarios).pack(side="left", padx=(6, 0))
        ttk.Button(buttons, text="关闭", style="Ghost.TButton",
                   command=self._close).pack(side="right")
        for variable in (self.sale_time_var, self.sale_date_var, self.lead_var):
            variable.trace_add("write", lambda *_args: self._update_hint())
        self.protocol("WM_DELETE_WINDOW", self._close)
        self.bind("<Escape>", lambda event: self._close())
        self.refresh()
        self._update_hint()

    # ---------------- helpers ----------------

    def _selected_name(self) -> str:
        selection = self.name_list.curselection()
        if not selection:
            return ""
        index = selection[0]
        return str(self.name_list.get(index))

    def _use_preset(self, value: str) -> None:
        self.name_var.set(value)

    def _summary(self, name: str) -> str:
        record = self.app.scenarios.get(name) or {}
        snapshot = record.get("snapshot") or {}
        trip = "%s→%s %s" % (
            snapshot.get("from_station", ""), snapshot.get("to_station", ""),
            snapshot.get("train_date", ""),
        )
        trains = str(snapshot.get("trains", "") or "").strip() or "自动选车"
        seats = "/".join(snapshot.get("seats") or []) or "未选席别"
        try:
            sale_dt = scenario_sale_datetime(record)
            sale_text = sale_dt.strftime("%Y-%m-%d %H:%M")
        except Exception as exc:
            sale_text = "开售时间无效：%s" % exc
        mode = "只读观测（不下单）" if (
            self.observe_available and record.get("auto_mode") == "observe"
        ) else "开售抢票"
        schedule = (
            "预约：开售前 %s 分钟自动开始（%s）" % (record.get("lead_minutes", 3), mode)
            if record.get("auto_start") else "预约：未启用"
        )
        lines = [
            "%s\n车次：%s；席别：%s\n开售：%s；%s" % (trip, trains, seats, sale_text, schedule),
            _pacing_summary(snapshot),
        ]
        if record.get("snapshot_migrated"):
            lines.append("提示：该方案已按新默认迁移（极速开售关闭、冲刺窗口 30 秒），可再次编辑后重新保存。")
        if record.get("last_triggered_at"):
            lines.append("上次触发：%s" % record["last_triggered_at"])
        if record.get("last_result_outcome"):
            result_text = str(record["last_result_outcome"])
            if record.get("last_result_at"):
                result_text += "（%s）" % record["last_result_at"]
            if record.get("last_result_message"):
                result_text += "：%s" % record["last_result_message"]
            lines.append("上次结果：" + result_text)
        elif record.get("last_triggered_at"):
            lines.append("上次结果：已触发（运行尚未结束或结果未回写）")
        return "\n".join(lines)

    def refresh(self, select: str | None = None) -> None:
        current = select if select is not None else self._selected_name()
        names = sorted(self.app.scenarios.keys())
        self.name_list.delete(0, "end")
        for name in names:
            self.name_list.insert("end", name)
        if current in names:
            index = names.index(current)
            self.name_list.selection_set(index)
            self.name_list.see(index)
            self._show(name)
        elif names:
            self.name_list.selection_set(0)
            self._show(names[0])
        else:
            self.detail_var.set("还没有保存的方案：填写名称后点「保存当前为方案」。")
            self._update_hint()

    def _show(self, name: str) -> None:
        record = self.app.scenarios.get(name)
        if record is None:
            return
        self.name_var.set(name)
        self.sale_time_var.set(str(record.get("sale_time", "08:00")))
        self.sale_date_var.set(str(record.get("sale_date", "")))
        self.lead_var.set(str(record.get("lead_minutes", 3)))
        self.auto_var.set(bool(record.get("auto_start", False)))
        self.observe_var.set(bool(self.observe_available and record.get("auto_mode") == "observe"))
        self.detail_var.set(self._summary(name))
        self._update_hint()

    def _on_select(self, _event=None) -> None:
        name = self._selected_name()
        if name:
            self._show(name)

    def _update_hint(self, *_args) -> None:
        try:
            name = str(self.name_var.get() or "").strip() or "（未命名）"
            if self.auto_var.get():
                lead = int(float(self.lead_var.get()))
                self.hint_var.set(
                    "「%s」将在开售前 %d 分钟自动载入并开始%s；程序需保持运行（最小化到托盘也会继续计时）。"
                    % (
                        name, lead,
                        "只读观测" if (self.observe_available and self.observe_var.get()) else "开售抢票",
                    )
                )
            else:
                self.hint_var.set("提示：保存后勾选「预约自动开始」，到开售前几分钟自动载入并待命。")
        except (TypeError, ValueError):
            self.hint_var.set("提前分钟数应为 1 到 60 的整数。")

    # ---------------- actions ----------------

    def _save(self) -> None:
        name = str(self.name_var.get() or "").strip()
        try:
            self.app.save_scenario(
                name,
                sale_date=str(self.sale_date_var.get() or "").strip(),
                sale_time=str(self.sale_time_var.get() or "").strip(),
                lead_minutes=self.lead_var.get(),
                auto_start=bool(self.auto_var.get()),
                auto_mode="observe" if (self.observe_available and self.observe_var.get()) else "sale",
            )
        except Exception as exc:
            messagebox.showwarning("保存方案失败", str(exc), parent=self)
            return
        self.refresh(select=name)
        self.detail_var.set("已保存方案「%s」。\n%s" % (name, self._summary(name)))

    def _load_selected(self) -> None:
        name = self._selected_name() or str(self.name_var.get() or "").strip()
        if not name or name not in self.app.scenarios:
            messagebox.showinfo("载入方案", "请先在左侧选择一个已保存的方案。", parent=self)
            return
        if self.app.load_scenario(name):
            self._show(name)
            self.detail_var.set("已载入方案「%s」到主界面。\n%s" % (name, self._summary(name)))

    def _delete_selected(self) -> None:
        name = self._selected_name()
        if not name:
            return
        if not messagebox.askyesno("删除方案", "确定删除方案「%s」吗？" % name, parent=self):
            return
        self.app.delete_scenario(name)
        self.refresh()

    def _export_scenarios(self) -> None:
        """导出方案库为 JSON（只含方案设置，不含账号 Cookie/绑定）。"""
        path = filedialog.asksaveasfilename(
            parent=self, defaultextension=".json", initialfile="12306场景方案.json",
            filetypes=[("JSON", "*.json")],
        )
        if not path:
            return
        try:
            export_scenarios_to_file(self.app.scenarios, path)
        except Exception as exc:
            messagebox.showwarning("导出方案失败", str(exc), parent=self)
            return
        self.app.log("已导出场景方案库到：%s（不含账号/Cookie）" % path)
        messagebox.showinfo(
            "导出完成",
            "已导出 %d 个方案到：\n%s\n\n文件只含方案设置，不含账号 Cookie/令牌与账号绑定。"
            % (len(self.app.scenarios), path),
            parent=self,
        )

    def _import_scenarios(self) -> None:
        """从 JSON 导入方案（逐条校验；同名方案确认后覆盖）。"""
        path = filedialog.askopenfilename(
            parent=self, filetypes=[("JSON", "*.json"), ("所有文件", "*.*")],
        )
        if not path:
            return
        try:
            imported, errors = import_scenarios_from_file(path)
        except Exception as exc:
            messagebox.showwarning("导入方案失败", str(exc), parent=self)
            return
        if not imported:
            messagebox.showwarning(
                "导入方案", "没有可导入的有效方案。\n" + "\n".join(errors[:5]), parent=self,
            )
            return
        existing = sorted(set(imported) & set(self.app.scenarios))
        if existing and not messagebox.askyesno(
            "导入方案",
            "以下同名方案已存在，导入会覆盖它们：\n%s\n\n继续导入？" % "、".join(existing),
            parent=self,
        ):
            return
        self.app.scenarios.update(imported)
        try:
            save_scenarios(self.app.scenarios)
        except Exception as exc:
            messagebox.showwarning("保存方案失败", str(exc), parent=self)
            return
        self.refresh(select=sorted(imported)[0])
        summary = "已导入 %d 个方案" % len(imported)
        if existing:
            summary += "（覆盖同名 %d 个）" % len(existing)
        if errors:
            summary += "；跳过 %d 条无效记录" % len(errors)
        self.app.log(summary)
        messagebox.showinfo("导入完成", summary, parent=self)

    def _close(self) -> None:
        try:
            self.app._scenario_dialog = None
        except Exception:
            pass
        self.destroy()
