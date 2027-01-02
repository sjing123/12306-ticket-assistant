# -*- coding: utf-8 -*-
"""智能候选组合 / 开售前条件体检窗口。"""
from __future__ import annotations

import tkinter as tk
from tkinter import messagebox, ttk

from candidate_checkup import REASON_LABELS
from candidate_plan import build_candidate_plan, summarize_plan
from ui_kit import (
    AMBER_DARK, AMBER_SOFT, BG, Card, DialogHeader, GREEN_DARK, GREEN_SOFT,
    MUTED, PRIMARY_DARK, RED_DARK, RED_SOFT, SURFACE, TEXT, TEXT_SECONDARY,
)


class CandidatePlanDialog(tk.Toplevel):
    def __init__(self, app, target, *, sale_date="", sale_time="", now=None):
        super().__init__(app)
        self.app = app
        self.target = target
        self.plan = build_candidate_plan(
            target, now=now, sale_date=sale_date, sale_time=sale_time,
        )
        self.title("候选组合与开售前条件体检")
        self.configure(bg=BG)
        self.resizable(True, True)
        self.transient(app)
        DialogHeader(
            self, "候选组合 / 条件体检",
            "开始抢票前先看：会尝试哪些站对和席别，以及哪些条件可能把候选砍得太少",
        ).pack(fill="x")
        card = Card(self, padding=(18, 14))
        card.pack(fill="both", expand=True, padx=16, pady=14)
        body = card.body
        status = (
            "可以开始（有提醒）" if self.plan.ok and self.plan.warnings
            else ("可以开始" if self.plan.ok else "存在必须调整的问题")
        )
        status_color = GREEN_SOFT if self.plan.ok else RED_SOFT
        status_fg = GREEN_DARK if self.plan.ok else RED_DARK
        tk.Label(
            body, text=status + "｜" + "候选 %d 个：站对 %d × 席别 %d"
            % (len(self.plan.combos), self.plan.route_count, self.plan.seat_count),
            bg=status_color, fg=status_fg, anchor="w", padx=10, pady=7,
            font=("Microsoft YaHei UI", 10, "bold"),
        ).pack(fill="x", pady=(0, 8))
        run_row = tk.Frame(body, bg=SURFACE)
        run_row.pack(fill="x", pady=(0, 8))
        self.readonly_btn = ttk.Button(
            run_row, text="只读查询体检（不下单）", style="Accent.TButton",
            command=lambda: self.app.start_candidate_checkup(self),
        )
        self.readonly_btn.pack(side="left")
        self.readonly_var = tk.StringVar(value="尚未进行 12306 只读查询；点击按钮检查真实车次与余票/候补状态。")
        tk.Label(
            run_row, textvariable=self.readonly_var, bg=SURFACE, fg=TEXT_SECONDARY,
            anchor="w", justify="left", wraplength=580, font=("Microsoft YaHei UI", 9),
        ).pack(side="left", padx=(10, 0), fill="x", expand=True)
        self.matrix_frame = tk.Frame(body, bg=SURFACE)
        self.matrix_frame.pack(fill="x", pady=(0, 8))
        self.suggestions_frame = tk.Frame(body, bg=SURFACE)
        self.suggestions_frame.pack(fill="x")

        issue_box = tk.Frame(body, bg=SURFACE)
        issue_box.pack(fill="x")
        if not self.plan.issues:
            tk.Label(
                issue_box, text="体检通过：没有发现明显问题。", bg=SURFACE, fg=GREEN_DARK,
                anchor="w", font=("Microsoft YaHei UI", 9),
            ).pack(fill="x", pady=2)
        for issue in self.plan.issues:
            if issue.level == "error":
                bg, fg, prefix = RED_SOFT, RED_DARK, "必须调整"
            elif issue.level == "warn":
                bg, fg, prefix = AMBER_SOFT, AMBER_DARK, "建议调整"
            else:
                bg, fg, prefix = "#EAF2FF", TEXT_SECONDARY, "提示"
            row = tk.Frame(issue_box, bg=bg)
            row.pack(fill="x", pady=(2, 2))
            tk.Label(
                row, text="[%s] %s：%s" % (prefix, issue.title, issue.detail),
                bg=bg, fg=fg, anchor="w", justify="left", wraplength=740,
                font=("Microsoft YaHei UI", 9),
            ).pack(fill="x", padx=8, pady=5)

        self.list_title_var = tk.StringVar(value="优先尝试的候选（站对优先级 → 席别优先级）")
        tk.Label(
            body, textvariable=self.list_title_var,
            bg=SURFACE, fg=TEXT, anchor="w", font=("Microsoft YaHei UI", 10, "bold"),
        ).pack(fill="x", pady=(10, 4))
        text_frame = tk.Frame(body, bg=SURFACE)
        text_frame.pack(fill="both", expand=True)
        box = tk.Text(
            text_frame, height=12, bg=SURFACE, fg=TEXT, relief="flat",
            font=("Microsoft YaHei UI", 9), wrap="word",
        )
        scroll = ttk.Scrollbar(text_frame, orient="vertical", command=box.yview)
        box.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        box.pack(side="left", fill="both", expand=True)
        lines = []
        for index, combo in enumerate(self.plan.combos[:200], 1):
            lines.append("%02d. %s  [%s→%s]" % (index, combo.label, combo.from_code, combo.to_code))
        if len(self.plan.combos) > 200:
            lines.append("……其余 %d 个组合未逐行显示（共 %d 个）" % (len(self.plan.combos) - 200, len(self.plan.combos)))
        box.insert("1.0", "\n".join(lines) or "（没有可用组合）")
        self.combos_box = box
        self._plan_lines = lines or ["（没有可用组合）"]
        box.configure(state="disabled")
        actions = tk.Frame(body, bg=SURFACE)
        actions.pack(fill="x", pady=(10, 0))
        ttk.Button(actions, text="关闭", command=self.destroy, style="Ghost.TButton").pack(side="right")
        self.bind("<Escape>", lambda event: self.destroy())
        self.update_idletasks()
        self.geometry("860x640")
        self.minsize(720, 500)

    def set_checking(self, text="正在执行 12306 只读查询体检 …"):
        self.readonly_var.set(text)
        try:
            self.readonly_btn.configure(state="disabled")
        except tk.TclError:
            pass

    def set_readonly_result(self, result, error=""):
        try:
            self.readonly_btn.configure(state="normal")
        except tk.TclError:
            pass
        if error:
            self.readonly_var.set("只读查询体检失败：" + str(error))
            return
        removed = result.get("removed") or {}
        parts = [
            "%s %d" % (REASON_LABELS.get(k, k), int(v))
            for k, v in removed.items() if int(v or 0)
        ]
        summary = (
            "只读查询：%d 个站对；12306 返回去重车次 %d；可购 %d；可候补 %d；未起售 %d%s；被条件排除 %s"
            % (
                int(result.get("route_requests", 0) or 0),
                int(result.get("unique_rows", 0) or 0),
                int(result.get("direct_matches", 0) or 0),
                int(result.get("waitlist_matches", 0) or 0),
                int(result.get("presale_count", 0) or 0),
                ("（最近 %s 起售）" % min(
                    (str(item.get("sale_time")) for item in (result.get("presale") or []) if item.get("sale_time")),
                    default="以12306为准",
                )),
                "、".join(parts) if parts else "无",
            )
        )
        conclusion = self._conclusion_text(result)
        if conclusion:
            summary += "\n" + conclusion
        self.readonly_var.set(summary)
        try:
            self._render_matrix(result)
        except Exception:
            # 展示失败不影响关闭窗口；查询结果状态仍保留在上方文本里。
            pass
        try:
            self._render_detail(result)
        except Exception:
            pass

    def _conclusion_text(self, result) -> str:
        rows = result.get("train_rows") or []
        direct_rows = [row for row in rows if row.get("outcome") == "direct"]
        if direct_rows:
            show = []
            for row in direct_rows[:3]:
                bought = [
                    seat for seat, text in (row.get("seats") or {}).items()
                    if str(text).startswith("可购")
                ]
                show.append("%s %s→%s %s" % (
                    row.get("train_code", ""), row.get("start_time", ""),
                    row.get("arrive_time", ""), "、".join(bought),
                ))
            more = " 等 %d 趟" % len(direct_rows) if len(direct_rows) > 3 else ""
            return "结论：现在可购 —— " + "；".join(show) + more
        if int(result.get("waitlist_matches") or 0):
            return "结论：当前没有直接可购票；%d 个候补候选可排（需在 12306 手动提交候补）。" % int(
                result.get("waitlist_matches") or 0
            )
        if int(result.get("presale_count") or 0):
            return "结论：当前没有可购/候补票；%d 趟车未起售（起售时间见下方明细）。" % int(
                result.get("presale_count") or 0
            )
        removed = {k: int(v or 0) for k, v in (result.get("removed") or {}).items()}
        ranked = sorted([(v, k) for k, v in removed.items() if v], reverse=True)
        if ranked:
            top_value, top_key = ranked[0]
            return (
                "结论：当前条件下没有可购/候补/未起售票；主要被「%s」排除（%d 项）——见下方可调整项。"
                % (REASON_LABELS.get(top_key, top_key), top_value)
            )
        return "结论：当前条件下没有匹配到任何可购/候补/未起售票。"

    def _render_detail(self, result):
        rows = result.get("train_rows") or []
        suggestions = result.get("suggestions") or []
        if not rows and not suggestions:
            return
        box = getattr(self, "combos_box", None)
        if box is None:
            return
        seats = list(getattr(self.target, "seats", ()) or ())
        lines = ["只读查询车次明细（本次实时快照；仅列当前行程站对实际返回的车次）"]
        if rows:
            lines.append("车次 | 时间 | 历时 | %s | 结论" % " | ".join(seats))
            for row in rows[:40]:
                cells = [
                    str((row.get("seats") or {}).get(seat, "—")) for seat in seats
                ]
                lines.append("%s | %s→%s | %s | %s | %s" % (
                    row.get("train_code", ""),
                    row.get("start_time", ""), row.get("arrive_time", ""),
                    row.get("duration", "") or "-",
                    " | ".join(cells),
                    row.get("verdict", ""),
                ))
            if len(rows) > 40:
                lines.append("……其余 %d 趟未逐行显示" % (len(rows) - 40))
        if suggestions:
            lines.append("")
            lines.append("可调整项（按被条件排除的数量给出建议）：")
            for item in suggestions:
                lines.append("· " + str(item))
        plan_text = "\n".join(getattr(self, "_plan_lines", []) or [])
        text = (
            "\n".join(lines)
            + "\n\n—— 优先尝试的候选（站对优先级 → 席别优先级）——\n"
            + plan_text
        )
        try:
            box.configure(state="normal")
            box.delete("1.0", "end")
            box.insert("1.0", text)
            box.configure(state="disabled")
            self.list_title_var.set("只读查询车次明细与优先候选（可滚动查看）")
        except tk.TclError:
            pass
        self._render_suggestion_actions(result.get("suggestion_actions") or [])

    def _render_suggestion_actions(self, actions):
        """在体检建议后渲染「一键应用并重查」按钮（只改界面当前条件，不自动保存偏好/场景）。"""
        frame = getattr(self, "suggestions_frame", None)
        if frame is None:
            return
        for child in frame.winfo_children():
            child.destroy()
        valid = [
            action for action in (actions or [])
            if isinstance(action, dict) and action.get("kind") and action.get("label")
        ]
        if not valid:
            return
        try:
            tk.Label(
                frame, text="按建议调整并重新体检：", bg=SURFACE, fg=TEXT_SECONDARY,
                font=("Microsoft YaHei UI", 8, "bold"),
            ).pack(side="left", pady=(0, 4))
            for action in valid:
                ttk.Button(
                    frame, text=str(action["label"]), style="SmallAccent.TButton",
                    command=lambda item=dict(action): self._apply_suggestion(item),
                ).pack(side="left", padx=(6, 0), pady=(0, 4))
        except tk.TclError:
            pass

    def _apply_suggestion(self, action):
        """按体检建议调整当前行程条件（及主界面相应控件），并立即重新发起只读体检。"""
        kind = str((action or {}).get("kind") or "")
        app = self.app
        try:
            from dataclasses import replace
            from domain import TRAIN_TYPE_CODES

            if kind == "clear_trains":
                target = replace(self.target, trains=())
                var = getattr(app, "trains_var", None)
                if var is not None:
                    var.set("")
                note = "已清空优先车次"
            elif kind == "enable_all_types":
                target = replace(self.target, train_types=tuple(TRAIN_TYPE_CODES))
                type_vars = getattr(app, "train_type_vars", None) or {}
                for code in TRAIN_TYPE_CODES:
                    var = type_vars.get(code)
                    if var is not None:
                        var.set(True)
                note = "已勾选全部车次类型"
            elif kind == "clear_depart":
                target = replace(self.target, depart_from="00:00", depart_to="23:59")
                mode_var = getattr(app, "time_mode_var", None)
                if mode_var is not None and mode_var.get() == "exact":
                    var = getattr(app, "depart_enabled_var", None)
                    if var is not None:
                        var.set(False)
                else:
                    for attr, value in (("depart_from_var", "00:00"), ("depart_to_var", "23:59")):
                        var = getattr(app, attr, None)
                        if var is not None:
                            var.set(value)
                note = "已取消出发时间限制"
            elif kind == "clear_arrive":
                target = replace(self.target, arrive_from="00:00", arrive_to="23:59")
                mode_var = getattr(app, "time_mode_var", None)
                if mode_var is not None and mode_var.get() == "exact":
                    var = getattr(app, "arrive_enabled_var", None)
                    if var is not None:
                        var.set(False)
                else:
                    for attr, value in (("arrive_from_var", "00:00"), ("arrive_to_var", "23:59")):
                        var = getattr(app, attr, None)
                        if var is not None:
                            var.set(value)
                note = "已取消到达时间限制"
            else:
                return
            self.target = target
        except Exception as exc:
            messagebox.showwarning("调整失败", "应用体检建议失败：%s" % exc, parent=self)
            return
        log = getattr(app, "log", None)
        if callable(log):
            log("已按体检建议调整条件：%s，并重新体检" % note)
        app.start_candidate_checkup(self)

    def _render_matrix(self, result):
        for child in self.matrix_frame.winfo_children():
            child.destroy()
        matrix = result.get("matrix") or []
        target = self.target
        seats = list(getattr(target, "seats", ()) or ())
        if not matrix or not seats:
            return
        tk.Label(
            self.matrix_frame,
            text="只读查询结果矩阵（行=站对，列=席别；单元格=具体车次/余票/候补/未起售）",
            bg=SURFACE, fg=TEXT, anchor="w", font=("Microsoft YaHei UI", 9, "bold"),
        ).grid(row=0, column=0, sticky="w", pady=(0, 3))
        for col, seat in enumerate(seats, 1):
            tk.Label(
                self.matrix_frame, text=seat, bg="#EEF4FC", fg=PRIMARY_DARK,
                padx=8, pady=3, font=("Microsoft YaHei UI", 8, "bold"),
            ).grid(row=0, column=col, sticky="ew", padx=1)
        self.matrix_frame.grid_columnconfigure(0, weight=2)
        for col in range(1, len(seats) + 1):
            self.matrix_frame.grid_columnconfigure(col, weight=1)
        colors = {
            "可购": (GREEN_SOFT, GREEN_DARK),
            "候补": ("#FFF4D6", "#92400E"),
            "无票": (RED_SOFT, RED_DARK),
            "无匹配车次": ("#F1F5F9", MUTED),
        }

        def cell_colors(status):
            text = str(status)
            if text.startswith("可购"):
                return colors["可购"]
            if text.startswith("候补"):
                return colors["候补"]
            if text.startswith("未起售"):
                return ("#EAF2FF", PRIMARY_DARK)
            if text.startswith("无票"):
                return colors["无票"]
            return colors["无匹配车次"]

        for row_index, row in enumerate(matrix, 1):
            tk.Label(
                self.matrix_frame,
                text="%s（返回 %d 趟 / 命中 %d 趟）" % (
                    row["route"], row.get("train_count", 0), row.get("matched_count", 0),
                ),
                bg=SURFACE, fg=TEXT, anchor="w", padx=4, pady=3,
                font=("Microsoft YaHei UI", 8),
            ).grid(row=row_index, column=0, sticky="w")
            for col, seat in enumerate(seats, 1):
                status = (row.get("seats") or {}).get(seat, "—")
                bg, fg = cell_colors(status)
                tk.Label(
                    self.matrix_frame, text=status, bg=bg, fg=fg, padx=6, pady=3,
                    font=("Microsoft YaHei UI", 8, "bold"), wraplength=150, justify="left",
                ).grid(row=row_index, column=col, sticky="ew", padx=1, pady=1)
        presale = result.get("presale") or []
        if presale:
            lines = []
            for item in presale[:12]:
                lines.append(
                    "%s %s→%s：%s 起售（%s）"
                    % (
                        item.get("train_code", ""), item.get("start_time", ""),
                        item.get("arrive_time", ""),
                        item.get("sale_time") or "以12306为准",
                        "、".join(item.get("seats") or ()),
                    )
                )
            tk.Label(
                self.matrix_frame,
                text="已排班但尚未起售的车次：" + "；".join(lines),
                bg=SURFACE, fg=PRIMARY_DARK, anchor="w", justify="left",
                wraplength=760, font=("Microsoft YaHei UI", 8),
            ).grid(row=len(matrix) + 1, column=0, columnspan=len(seats) + 1, sticky="w", pady=(6, 0))
