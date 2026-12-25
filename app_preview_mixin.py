# -*- coding: utf-8 -*-
"""App 的可选票预览/应用车次方法（从 app.py 拆出的 PreviewMixin，保持原有行为）。"""
from __future__ import annotations

import threading
import tkinter as tk
from tkinter import messagebox

from app_helpers import _split_train_codes
from background_tasks import HEARTBEAT_GRACE_MS, route_budget_ms
from domain import MODE_WATCH, SEAT_CHOICES, TRAIN_TYPE_CODES, TRAIN_TYPE_LABELS
from errors import AuthExpired
from logging_utils import redact_text
from query import (
    RouteTicketCollector, candidate_and_waitlist_report, discover_query_path,
    query, train_type_key,
)
from session import RailSession
from ui_dialogs import PreviewDialog


class PreviewMixin:

    def preview_tickets(self):
        if self._is_busy():
            self.log("当前有任务或登录检查在进行，请稍候")
            return
        try:
            target, _ = self._collect(MODE_WATCH)
        except ValueError as exc:
            messagebox.showwarning("选票条件需调整", str(exc), parent=self)
            return
        chosen = self._chosen_accounts()
        if not chosen:
            messagebox.showwarning(
                "还没有可用账号",
                "请先点右上角「扫码登录」，登录并勾选要参与的账号后再查询余票。",
                parent=self,
            )
            return
        self._save_preferences()
        if self._task_registry.active_count("preview") > 0:
            self.log("上一次可选票查询仍在后台收尾，本次暂不发起新查询（避免线程堆积）")
            self.state_var.set("上一次可选票查询仍在后台收尾，请稍候再试")
            return
        self._previewing = True
        self._preview_generation = int(getattr(self, "_preview_generation", 0) or 0) + 1
        generation = self._preview_generation
        task = self._task_registry.start("preview", generation, label="查询可选票")
        if task is None:
            self._previewing = False
            self.log("可选票查询并发已达上限，本次未发起")
            self.state_var.set("上一次可选票查询仍在后台收尾，请稍候再试")
            return
        self._preview_task = task
        self._preview_cancel = task.cancel_event
        cancel_event = task.cancel_event
        budget_ms = route_budget_ms(len(target.route_options()))
        self._preview_budget_seconds = round(budget_ms / 1000.0, 1)
        self._update_controls()
        self.state_var.set("正在按当前选票条件查询可选票 ...")
        account, cookie = chosen[0]
        self.log("使用账号 %s 按主界面当前行程查询可选票（只查询，不会下单）" % account)
        threading.Thread(
            target=self._preview_worker,
            args=(account, cookie, target, self.time_mode_var.get(), generation, cancel_event, task),
            name="ticket-preview", daemon=True,
        ).start()
        self._arm_watchdog("_preview_watchdog", budget_ms, self._preview_timeout)

    def _preview_timeout(self):
        self._preview_watchdog = None
        if not getattr(self, "_previewing", False):
            return
        # 网络请求可能卡在系统层；解除界面等待，旧线程返回后按 generation 丢弃。
        cancel = getattr(self, "_preview_cancel", None)
        if cancel is not None:
            cancel.set()
        old_generation = getattr(self, "_preview_generation", 0)
        registry = self.__dict__.get("_task_registry")
        if registry is not None:
            registry.cancel("preview", old_generation)
        self._preview_task = None
        self._previewing = False
        self._preview_generation = int(getattr(self, "_preview_generation", 0) or 0) + 1
        self._update_controls()
        seconds = getattr(self, "_preview_budget_seconds", 30.0)
        self.state_var.set(
            "查询可选票超时（%g 秒），已解除界面锁定；后台旧查询正在收尾，完成前暂不能重试" % seconds
        )
        self.log(
            "查询可选票超时（%g 秒），已解除界面锁定；已请求取消后台查询并关闭会话，旧结果将被忽略" % seconds
        )

    def _preview_worker(self, account, cookie, target, time_mode="exact",
                        generation=None, cancel_event=None, task=None):
        sess = None

        def cancelled():
            return cancel_event is not None and cancel_event.is_set()

        def progress(text):
            if task is not None:
                task.heartbeat(text)
            if generation is not None:
                self.events.put(("preview_progress", (generation, text)))

        try:
            progress("正在初始化 12306 查询会话 …")
            sess = RailSession(cookie, background_interval=3.0, transaction_interval=0.5)
            if task is not None:
                task.attach_session(sess)
            sess.bootstrap()
            if cancelled():
                return
            progress("正在获取余票查询路径 …")
            query_url = discover_query_path(sess)
            if cancelled():
                return
            route_options = target.route_options()
            collector = RouteTicketCollector(route_options)
            total_routes = len(route_options)
            while True:
                pending = collector.pending_routes()
                if not pending:
                    break
                route = pending[0]
                if cancelled():
                    return
                progress("正在查询站对 %d/%d：%s …" % (
                    min(total_routes, len(collector.queried_routes) + 1),
                    total_routes, route.label,
                ))
                tickets, _ = query(
                    sess, target.train_date, route.from_code, route.to_code, query_url
                )
                collector.add(route, tickets)
                if cancelled():
                    return
            progress("正在整理候选结果 …")
            allowed_tickets = collector.tickets()
            found, waitlist_found, report = candidate_and_waitlist_report(
                allowed_tickets, target.trains, target.seats,
                passenger_count=max(1, len(target.passengers)),
                exclude_trains=target.exclude_trains,
                train_types=target.train_types,
                depart_from=target.depart_from, depart_to=target.depart_to,
                arrive_from=target.arrive_from, arrive_to=target.arrive_to,
                sort_by=target.sort_by,
            )
            report["station_ignored"] = collector.ignored_count
            report["unique_rows"] = len(collector.seen_rows)
            report["route_labels"] = [option.label for option in route_options]
            report["route_requests"] = len(collector.queried_routes)
            report["route_skips"] = len(collector.skipped_routes())
            report["duplicate_rows"] = collector.duplicate_rows
            report["time_mode"] = time_mode
            allowed_routes = collector.allowed_routes

            def decorate(matches):
                decorated = []
                for ticket, seat in matches:
                    actual_codes = (
                        str(ticket.get("from_code") or "").strip().upper(),
                        str(ticket.get("to_code") or "").strip().upper(),
                    )
                    actual_route = allowed_routes[actual_codes]
                    item = dict(ticket)
                    item["_route_label"] = actual_route.label
                    item["_route_changed"] = (
                        actual_route.from_code != target.from_code
                        or actual_route.to_code != target.to_code
                    )
                    decorated.append((item, seat))
                return decorated

            candidates = decorate(found)
            waitlist_items = decorate(waitlist_found)
            self.events.put(("preview_done", (candidates, None, target, report, waitlist_items, generation)))
        except AuthExpired as exc:
            self.events.put((
                "preview_done", (None, "登录态失效：" + redact_text(exc), target, None, [], generation),
            ))
        except Exception as exc:
            self.events.put((
                "preview_done", (None, "查询失败：" + redact_text(exc), target, None, [], generation),
            ))
        finally:
            if sess is not None:
                try:
                    sess.close()
                except Exception:
                    pass
            if task is not None:
                task.finish()

    @staticmethod
    def _preview_empty_detail(target, report):
        report = report or {}
        lines = []
        routes = report.get("route_labels") or [option.label for option in target.route_options()]
        lines.append("允许的到发站组合：" + "、".join(routes))
        total = int(report.get("total", 0) or 0)
        unique_rows = int(report.get("unique_rows", total) or 0)
        ignored = int(report.get("station_ignored", 0) or 0)
        lines.append("12306 返回去重车次 %d 趟，其中 %d 趟属于允许站点。" % (unique_rows, total))
        if ignored:
            lines.append("另有 %d 趟不在站点白名单内（例如邵阳北等），已排除。" % ignored)
        removed = report.get("removed") or {}
        examples = report.get("examples") or {}
        reasons = []
        if removed.get("not_whitelisted"):
            reasons.append("“优先车次”白名单排除了 %d 趟。" % removed["not_whitelisted"])
        if removed.get("excluded_trains"):
            reasons.append("“排除车次”排除了 %d 趟。" % removed["excluded_trains"])
        if removed.get("train_type"):
            ex = examples.get("train_type") or []
            ex_text = "、".join(
                "%s（%s）" % (
                    item.get("train_code", ""),
                    TRAIN_TYPE_LABELS.get(item.get("train_type"), item.get("train_type", "")),
                )
                for item in ex
            )
            allowed_types = report.get("allowed_types") or []
            missing_types = [
                TRAIN_TYPE_LABELS[code] for code in TRAIN_TYPE_CODES
                if code not in allowed_types
            ]
            detail = "“首选类型”排除了 %d 趟" % removed["train_type"]
            if ex_text:
                detail += "，例如 %s" % ex_text
            if missing_types:
                detail += "；当前未勾选：%s" % "、".join(missing_types)
            reasons.append(detail + "。")
        if removed.get("not_bookable"):
            reasons.append("12306 标记为暂不可订的有 %d 趟。" % removed["not_bookable"])
        if removed.get("missing_secret"):
            reasons.append("缺少下单凭证的有 %d 趟。" % removed["missing_secret"])
        windows = report.get("time_windows") or {}
        if removed.get("depart_time"):
            ex = examples.get("depart_time") or []
            ex_text = "、".join(
                "%s %s" % (item.get("train_code", ""), item.get("start_time", ""))
                for item in ex
            )
            detail = "出发时间窗 %s–%s 排除了 %d 趟" % (
                windows.get("depart_from", target.depart_from),
                windows.get("depart_to", target.depart_to),
                removed["depart_time"],
            )
            if ex_text:
                detail += "，例如 %s" % ex_text
            reasons.append(detail + "。")
        if removed.get("arrive_time"):
            ex = examples.get("arrive_time") or []
            ex_text = "、".join(
                "%s %s" % (item.get("train_code", ""), item.get("arrive_time", ""))
                for item in ex
            )
            detail = "到达时间窗 %s–%s 排除了 %d 趟" % (
                windows.get("arrive_from", target.arrive_from),
                windows.get("arrive_to", target.arrive_to),
                removed["arrive_time"],
            )
            if ex_text:
                detail += "，例如 %s" % ex_text
            reasons.append(detail + "。")
        if removed.get("seat_or_inventory"):
            seats = "、".join(report.get("seat_order") or list(target.seats))
            ex = examples.get("seat_or_inventory") or []
            ex_text = "、".join(
                "%s（%s）" % (
                    item.get("train_code", ""),
                    "，".join(
                        "%s余票%s" % (seat, count)
                        for seat, count in (item.get("available") or {}).items()
                    ),
                )
                for item in ex[:2]
            )
            detail = "席别/余票排除了 %d 趟（只查 %s，需满足 %d 位乘车人）" % (
                removed["seat_or_inventory"], seats, report.get("required_passengers", 1),
            )
            if ex_text:
                detail += "，例如 %s" % ex_text
            reasons.append(detail + "。")
        if reasons:
            lines.append("")
            lines.append("主要是被以下条件筛掉：")
            lines.extend("• " + reason for reason in reasons[:7])
        waitlist_info = report.get("waitlist") or {}
        waitlist_count = int(waitlist_info.get("candidates", 0) or 0)
        lines.append("")
        if waitlist_count > 0:
            examples = report.get("waitlist_examples") or []
            example_text = "、".join(
                "%s %s %s" % (
                    item.get("train_code", ""), item.get("start_time", ""), item.get("seat", ""),
                )
                for item in examples[:5]
            )
            lines.append("官方候补提示（仅供引导，本程序不会自动提交候补）：")
            lines.append(
                "• 本次识别到 %d 个可候补的“车次+席别”组合%s。" % (
                    waitlist_count, ("，例如 " + example_text) if example_text else "",
                )
            )
            lines.append(
                "• 请打开 12306 官方 App 或网站，手动选择并提交候补；可候补组合、预付款、"
                "截止兑现时间等均以 12306 页面为准。"
            )
            lines.append(
                "• 候补排队期间建议停止同行程的自动占座，避免候补兑现与普通购票产生重复订单。"
            )
        else:
            lines.append(
                "官方候补提示：本次接口返回中没有识别到符合当前筛选条件的候补组合；"
                "如果 12306 官方页面显示可候补，请直接在官方 App 或网站手动办理。"
                "本程序只做识别与提醒，不会自动提交候补。"
            )
        if report.get("time_mode") == "exact":
            lines.append("")
            lines.append(
                "提示：当前是「具体时刻（目标±容差）」模式。界面的两个时刻分别是"
                "“目标出发时刻”和“目标到达时刻”，不是出发时段的起止边界。"
                "要按某段出发时间找票，请点「时间段范围」；到达不限制就选「全天」。"
            )
        if (
            report.get("time_mode") == "range"
            and windows.get("depart_to") not in (None, "23:59")
            and removed.get("depart_time")
        ):
            lines.append(
                "提示：出发时间上限当前为 %s，并未覆盖到 23:59；全天请直接选「全天」预设。"
                % windows.get("depart_to")
            )
        if (
            report.get("time_mode") == "range"
            and windows.get("arrive_to") not in (None, "23:59")
            and removed.get("arrive_time")
        ):
            lines.append(
                "提示：到达时间上限当前为 %s，并未覆盖到 23:59；全天请直接选「全天」预设。"
                % windows.get("arrive_to")
            )
        presale = report.get("presale") or []
        if presale:
            lines.append("")
            lines.append("另有 %d 趟已排班、尚未到起售时间的车次（不是无票）：" % len(presale))
            for item in presale[:12]:
                lines.append(
                    "  %s %s→%s：%s 起售（%s）"
                    % (
                        item.get("train_code", ""), item.get("start_time", ""),
                        item.get("arrive_time", ""),
                        item.get("sale_time") or "以12306为准",
                        "、".join(item.get("seats") or ()),
                    )
                )
        lines.append("")
        lines.append("这是当前全部筛选条件叠加后的结果，不代表 12306 上全天没有票。修改条件后请重新查询。")
        return "\n".join(lines)

    def _on_preview_progress(self, payload):
        generation, text = payload
        if generation != getattr(self, "_preview_generation", None) or not self._previewing:
            return
        self.state_var.set(str(text))
        task = self.__dict__.get("_preview_task")
        if task is not None and getattr(task, "generation", None) == generation:
            task.heartbeat(str(text))
            # 每收到一次阶段进度就续期：只要查询还在推进，就不会被固定 30 秒误杀；
            # 真正卡住时（连续 30 秒无任何进度）才由 watchdog 解锁并取消后台会话。
            self._preview_budget_seconds = round(HEARTBEAT_GRACE_MS / 1000.0, 1)
            self._arm_watchdog("_preview_watchdog", HEARTBEAT_GRACE_MS, self._preview_timeout)

    def _on_preview_done(self, payload):
        candidates, error, target, report, waitlist_items = payload[:5]
        generation = payload[5] if len(payload) > 5 else None
        if generation is not None and generation != getattr(self, "_preview_generation", generation):
            return
        try:
            if getattr(self, "_preview_watchdog", None) is not None:
                self.after_cancel(self._preview_watchdog)
        except tk.TclError:
            pass
        self._preview_watchdog = None
        waitlist_items = list(waitlist_items or [])
        self._previewing = False
        self._update_controls()
        if self._close_when_done:
            self._shutdown()
            return
        if error:
            self.state_var.set("可选票查询失败，请查看日志")
            self.log(error)
            messagebox.showerror("查询失败", error, parent=self)
            return
        if not candidates:
            presale_items = list((report or {}).get("presale") or [])
            presale_count = len(presale_items)
            if waitlist_items:
                self.state_var.set(
                    "当前无可直接购买车票；发现 %d 个官方候补候选%s，请选择可预选项"
                    % (len(waitlist_items), ("、%d 趟未起售" % presale_count) if presale_count else "")
                )
            elif presale_count:
                self.state_var.set(
                    "当前无可直接购买车票；发现 %d 趟尚未起售，请在候选窗口选择并应用" % presale_count
                )
            else:
                self.state_var.set("当前筛选条件下没有匹配车次，请查看筛选诊断")
            detail = self._preview_empty_detail(target, report)
            if waitlist_items or presale_items:
                self.log(
                    "可选票查询无直接可购车次，转为统一候选选择：候补 %d 个，未起售 %d 趟；%s"
                    % (len(waitlist_items), presale_count, detail.replace("\n", " | "))
                )
                if self._preview_dialog is not None:
                    self._preview_dialog.destroy()
                self._preview_dialog = PreviewDialog(
                    self, [], target, waitlist_items=waitlist_items,
                    presale_items=presale_items,
                )
                return
            self.log("可选票查询没有匹配车次：" + detail.replace("\n", " | "))
            messagebox.showinfo(
                "当前筛选条件下没有匹配车次",
                detail,
                parent=self,
            )
            return
        state_text = "找到 %d 个可购组合，请选择你需要的票" % len(candidates)
        if waitlist_items:
            state_text += "；另有 %d 个候补候选（需在 12306 手动提交）" % len(waitlist_items)
        self.state_var.set(state_text)
        if self._preview_dialog is not None:
            self._preview_dialog.destroy()
        self._preview_dialog = PreviewDialog(
            self, candidates, target, waitlist_items=waitlist_items,
            presale_items=(report or {}).get("presale") or [],
        )

    def apply_candidate(self, ticket: dict, seat: str):
        self.apply_candidates([(ticket, seat, "可购", "")])

    def apply_candidates(self, items):
        """应用一个或多个候选组合（可购/候补/未起售）到当前行程预选。"""
        selected = []
        for item in items or ():
            try:
                ticket, seat = item[0], item[1]
                kind = item[2] if len(item) > 2 else "可购"
                sale_time = item[3] if len(item) > 3 else ""
            except Exception:
                continue
            code = str((ticket or {}).get("train_code") or "").upper()
            if not code or not seat:
                continue
            selected.append((ticket, str(seat), str(kind or ""), str(sale_time or "")))
        if not selected:
            return
        codes = list(dict.fromkeys(code for code, _seat, _kind, _t in [
            (str(t.get("train_code") or "").upper(), s, k, st) for t, s, k, st in selected
        ] if code))
        self.trains_var.set(",".join(codes))
        excluded = [
            item for item in _split_train_codes(self.exclude_var.get())
            if item.upper() not in set(codes)
        ]
        self.exclude_var.set(",".join(excluded))
        seats = []
        for _ticket, seat, _kind, _sale in selected:
            if seat in SEAT_CHOICES and seat not in seats:
                seats.append(seat)
        if seats:
            self.selected_seats = seats + [s for s in self.selected_seats if s not in seats]
        for code in codes:
            type_code = train_type_key(code)
            if type_code in self.train_type_vars:
                self.train_type_vars[type_code].set(True)
        presale_times = [st for _t, _s, kind, st in selected if kind == "未起售" and st]
        if presale_times:
            sale_time = min(presale_times)
            self.sale_cfg["sale_date"] = self.date_var.get().strip()
            self.sale_cfg["sale_time"] = sale_time
        self._render_seat_list()
        self._save_preferences()
        routes = []
        for ticket, _seat, _kind, _sale in selected:
            label = str(ticket.get("_route_label") or "").strip()
            if label and label not in routes:
                routes.append(label)
        route_note = (" · " + "、".join(routes)) if routes else ""
        summary = "、".join("%s %s" % (
            str(t.get("train_code") or "").upper(), s
        ) for t, s, _k, _st in selected)
        tail = ""
        if presale_times:
            tail = "；未起售车次开售目标已设为 %s %s" % (
                self.sale_cfg["sale_date"], min(presale_times),
            )
        state = "已应用 %d 个预选组合：%s%s%s" % (
            len(selected), summary, route_note, tail,
        )
        self.state_var.set(state)
        self.log(state + "；点「开始抢票」后优先按这些车次和席别匹配")
        bound = [name for name, _ in self._chosen_accounts() if name in self.account_targets]
        if bound:
            self.log(
                "提示：账号 %s 使用各自绑定的行程，本次应用只更新主界面与未绑定账号；"
                "需更新绑定账号时请先「载入」其行程，修改后再点「重新绑定当前」"
                % "、".join(bound)
            )
