# -*- coding: utf-8 -*-
"""Watchdog 2.0：工作量预算、进度心跳续期、后台任务/会话收尾与并发上限。"""
from __future__ import annotations

import os
import tempfile
import threading
import time
import tkinter as tk
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

os.environ["TICKET12306_LOG_DIR"] = tempfile.mkdtemp(prefix="ticket12306_test_logs_")
os.environ["TICKET12306_TELEMETRY"] = "0"
os.environ["TICKET12306_SCENARIO_FILE"] = tempfile.mkdtemp(prefix="ticket12306_test_scen_") + "\\scenarios.json"

from background_tasks import (  # noqa: E402
    BackgroundTaskRegistry, HEARTBEAT_GRACE_MS, account_budget_ms, route_budget_ms,
)


class FakeSession:
    def __init__(self):
        self.closed = 0

    def close(self):
        self.closed += 1


class BackgroundTaskTest(unittest.TestCase):
    def test_registry_limit_and_finish_releases_slot(self):
        registry = BackgroundTaskRegistry()
        first = registry.start("preview", 1, "查询")
        self.assertIsNotNone(first)
        self.assertIsNone(registry.start("preview", 2, "查询2"))
        self.assertEqual(registry.active_count("preview"), 1)
        self.assertEqual(registry.active_count("checkup"), 0)
        first.finish()
        self.assertEqual(registry.active_count("preview"), 0)
        second = registry.start("preview", 2)
        self.assertIsNotNone(second)
        second.finish()

    def test_cancel_sets_event_closes_session_and_keeps_slot_until_finish(self):
        registry = BackgroundTaskRegistry()
        task = registry.start("preview", 7)
        session = FakeSession()
        task.attach_session(session)
        self.assertEqual(registry.cancel("preview", 7), 1)
        self.assertTrue(task.cancelled)
        self.assertEqual(session.closed, 1)
        # 旧线程还没退出：名额仍被占用，不能马上再发起新的查询。
        self.assertIsNone(registry.start("preview", 8))
        task.finish()
        self.assertEqual(registry.active_count("preview"), 0)
        self.assertIsNotNone(registry.start("preview", 8))

    def test_attach_session_after_cancel_closes_immediately(self):
        registry = BackgroundTaskRegistry()
        task = registry.start("checkup", 3)
        task.cancel()
        session = FakeSession()
        task.attach_session(session)
        self.assertEqual(session.closed, 1)
        task.finish()
        self.assertEqual(session.closed, 2)  # finish 兜底 close，幂等

    def test_cancel_all_and_snapshot(self):
        registry = BackgroundTaskRegistry()
        one = registry.start("login_check", 1)
        two = registry.start("keepalive", 1)
        snapshot = registry.snapshot()
        self.assertEqual({item["kind"] for item in snapshot}, {"login_check", "keepalive"})
        self.assertEqual(registry.cancel_all(), 2)
        self.assertTrue(one.cancelled and two.cancelled)
        one.finish()
        two.finish()
        self.assertEqual(registry.active_count(), 0)

    def test_workload_budgets_scale_with_workload_and_are_capped(self):
        self.assertGreaterEqual(route_budget_ms(1), HEARTBEAT_GRACE_MS)
        self.assertGreater(route_budget_ms(20), route_budget_ms(1))
        self.assertLessEqual(route_budget_ms(100), 240_000)
        self.assertGreaterEqual(account_budget_ms(1), HEARTBEAT_GRACE_MS)
        self.assertGreater(account_budget_ms(5), account_budget_ms(1))
        self.assertLessEqual(account_budget_ms(100), 180_000)


def _tk_available():
    try:
        root = tk.Tk()
        root.destroy()
        return True
    except Exception:
        return False


def _cleanup(app):
    try:
        for job in app.tk.call("after", "info"):
            try:
                app.after_cancel(job)
            except Exception:
                pass
    except Exception:
        pass
    app.destroy()


@unittest.skipUnless(_tk_available(), "Tk display not available")
class WatchdogAppTest(unittest.TestCase):
    def test_preview_heartbeat_renews_and_timeout_cancels_session_with_cap(self):
        import app as app_module
        app = app_module.App()
        try:
            app._previewing = True
            app._preview_generation = 3
            task = app._task_registry.start("preview", 3, label="查询可选票")
            app._preview_task = task
            app._preview_cancel = task.cancel_event
            session = FakeSession()
            task.attach_session(session)
            old_progress = task.last_progress_at
            time.sleep(0.03)
            app._on_preview_progress((3, "正在查询站对 1/30：长沙→邵阳 …"))
            self.assertGreater(task.last_progress_at, old_progress)
            self.assertEqual(app.state_var.get(), "正在查询站对 1/30：长沙→邵阳 …")
            self.assertEqual(app._preview_budget_seconds, 30.0)
            self.assertIsNotNone(app._preview_watchdog)
            app._preview_timeout()
            self.assertTrue(task.cancelled)
            self.assertGreaterEqual(session.closed, 1)
            self.assertFalse(app._previewing)
            self.assertEqual(app._preview_generation, 4)
            self.assertIn("超时", app.state_var.get())
            self.assertIn("后台旧查询正在收尾", app.state_var.get())
            # 旧线程还在收尾：registry 名额不让出，不能堆积第二个查询线程。
            self.assertIsNone(app._task_registry.start("preview", 4))
            task.finish()
            self.assertIsNotNone(app._task_registry.start("preview", 4))
            # 迟到的旧结果仍按 generation 丢弃。
            before = app.state_var.get()
            app._on_preview_done(([], "旧结果", None, {}, [], 3))
            self.assertEqual(app.state_var.get(), before)
        finally:
            for task in app._task_registry.active():
                task.finish()
            _cleanup(app)

    def test_preview_tickets_refuses_when_orphan_active(self):
        import app as app_module
        app = app_module.App()
        try:
            orphan = app._task_registry.start("preview", 1)
            app._is_busy = lambda: False
            app._collect = lambda mode: (
                type("T", (), {"route_options": lambda self: [1, 2, 3]})(), 4.0,
            )
            app._chosen_accounts = lambda: [("账号A", "cookie")]
            app._save_preferences = MagicMock()
            app.preview_tickets()
            self.assertEqual(app._task_registry.active_count("preview"), 1)
            self.assertIn("后台收尾", app.state_var.get())
            self.assertFalse(app._previewing)
            orphan.finish()
        finally:
            _cleanup(app)

    def test_login_check_and_keepalive_timeouts_cancel_tasks(self):
        import app as app_module
        app = app_module.App()
        try:
            task = app._task_registry.start("login_check", 2)
            app._login_check_task = task
            app._checking_login = True
            app._login_check_generation = 2
            app._login_check_budget_seconds = 48.0
            app._login_check_timeout()
            self.assertTrue(task.cancelled)
            self.assertFalse(app._checking_login)
            self.assertEqual(app._login_check_generation, 3)
            self.assertIn("48 秒", app.state_var.get())
            self.assertIsNone(app._task_registry.start("login_check", 3))
            task.finish()
            self.assertIsNotNone(app._task_registry.start("login_check", 3))

            keep_task = app._task_registry.start("keepalive", 4)
            app._keepalive_task = keep_task
            app._keepalive_running = True
            app._keepalive_generation = 4
            app._keepalive_budget_seconds = 66.0
            app._keepalive_timeout()
            self.assertTrue(keep_task.cancelled)
            self.assertFalse(app._keepalive_running)
            self.assertEqual(app._keepalive_generation, 5)
            keep_task.finish()
        finally:
            for item in app._task_registry.active():
                item.finish()
            _cleanup(app)

    def test_candidate_checkup_progress_renews_and_timeout_cancels(self):
        import app as app_module

        class FakeDialog:
            def __init__(self):
                self.checking = []
                self.results = []

            def winfo_exists(self):
                return True

            def set_checking(self, text="默认"):
                self.checking.append(text)

            def set_readonly_result(self, result, error):
                self.results.append((result, error))

        app = app_module.App()
        try:
            dialog = FakeDialog()
            app._candidate_checkup_dialog = dialog
            app._candidate_checkup_generation = 5
            task = app._task_registry.start("checkup", 5, label="只读查询体检")
            app._candidate_checkup_task = task
            app._candidate_checkup_budget_seconds = 60.0
            session = FakeSession()
            task.attach_session(session)
            old_progress = task.last_progress_at
            time.sleep(0.03)
            app._on_candidate_checkup_progress((5, "正在查询站对 1/8：长沙→邵阳 …"))
            self.assertGreater(task.last_progress_at, old_progress)
            self.assertIn("正在查询站对 1/8", dialog.checking[-1])
            self.assertEqual(app._candidate_checkup_budget_seconds, 30.0)
            self.assertIsNotNone(app._candidate_checkup_watchdog)
            app._candidate_checkup_timeout()
            self.assertTrue(task.cancelled)
            self.assertGreaterEqual(session.closed, 1)
            self.assertEqual(app._candidate_checkup_generation, 6)
            self.assertIn("超时", dialog.results[-1][1])
            self.assertIn("后台旧查询正在收尾", dialog.results[-1][1])
            self.assertIsNone(app._task_registry.start("checkup", 6))
            task.finish()
            self.assertIsNotNone(app._task_registry.start("checkup", 6))
        finally:
            for item in app._task_registry.active():
                item.finish()
            _cleanup(app)


class CandidateCheckupProgressTest(unittest.TestCase):
    def test_run_readonly_check_emits_progress_and_can_cancel(self):
        import ticket_core.candidate_checkup as module
        from candidate_checkup import ReadonlyCheckCancelled, run_readonly_check
        from domain import TripTarget
        target = TripTarget(
            "张家界", "长沙", "DYQ", "CSQ", "2027-01-07",
            seats=("一等座",), passengers=("张三",),
        )
        cancelled = threading.Event()
        cancelled.set()
        with self.assertRaises(ReadonlyCheckCancelled):
            run_readonly_check(target, "cookie", cancel_event=cancelled)

        progress = []
        fake = SimpleNamespace(bootstrap=MagicMock(), close=MagicMock())
        with patch.object(module, "RailSession", return_value=fake), \
                patch.object(module, "discover_query_path", return_value="https://example.invalid/q"), \
                patch.object(module, "query", return_value=([], "")), \
                patch.object(module, "candidate_and_waitlist_report", return_value=([], [], {
                    "total": 0, "removed": {}, "examples": {},
                })):
            result = run_readonly_check(
                target, "cookie", progress=progress.append,
                cancel_event=threading.Event(),
            )
        self.assertTrue(result["route_requests"] >= 1)
        joined = "\n".join(progress)
        self.assertIn("正在初始化 12306 查询会话", joined)
        self.assertIn("正在获取余票查询路径", joined)
        self.assertIn("正在查询站对 1/", joined)
        self.assertIn("正在整理候选结果", joined)
        fake.close.assert_called_once()


@unittest.skipUnless(_tk_available(), "Tk display not available")
class BattleActionAppTest(unittest.TestCase):
    def test_relax_and_requery_applies_relaxations_and_calls_preview(self):
        import app as app_module
        from domain import MODE_WATCH, SEAT_CHOICES, TripTarget
        app = app_module.App()
        try:
            app.trains_var.set("T3647")
            app.selected_seats = ["一等座"]
            app.time_mode_var.set("range")
            app.depart_from_var.set("06:00")
            app.depart_to_var.set("09:00")
            target = TripTarget(
                "张家界", "长沙", "DYQ", "CSQ", "2027-01-07",
                trains=("T3647",), seats=("一等座",), passengers=("张三",),
                depart_from="06:00", depart_to="09:00", arrive_from="08:00", arrive_to="12:00",
            )
            app._is_busy = lambda: False
            app.preview_tickets = MagicMock()
            with patch.object(app_module.messagebox, "askyesno", return_value=True) as ask:
                ok = app.relax_and_requery(target, {"last_removed": {"seat_or_inventory": 1}})
            self.assertTrue(ok)
            ask.assert_called_once()
            self.assertEqual(app.trains_var.get(), "")
            self.assertEqual(set(app.selected_seats), set(SEAT_CHOICES))
            self.assertEqual(len(app.selected_seats), len(SEAT_CHOICES))
            self.assertEqual(app.time_mode_var.get(), "range")
            self.assertEqual(app.depart_from_var.get(), "00:00")
            self.assertEqual(app.depart_to_var.get(), "23:59")
            self.assertEqual(app.arrive_from_var.get(), "00:00")
            self.assertEqual(app.arrive_to_var.get(), "23:59")
            app.preview_tickets.assert_called_once()
            # 已是全天/全席别/无优先车次时没有可放宽项，只提示不查询。
            app.preview_tickets.reset_mock()
            widest = TripTarget(
                "张家界", "长沙", "DYQ", "CSQ", "2027-01-07",
                seats=tuple(SEAT_CHOICES), passengers=("张三",),
                depart_from="00:00", depart_to="23:59", arrive_from="00:00", arrive_to="23:59",
            )
            with patch.object(app_module.messagebox, "showinfo") as info:
                self.assertFalse(app.relax_and_requery(widest, None))
            info.assert_called_once()
            app.preview_tickets.assert_not_called()
        finally:
            _cleanup(app)

    def test_continue_watch_starts_watch_and_schedules_auto_stop(self):
        import app as app_module
        from domain import MODE_WATCH
        app = app_module.App()
        try:
            app._is_busy = lambda: False
            competition = MagicMock()

            def fake_start(mode):
                app._running = True
                app._run_mode = mode
                app._competition = competition

            app.start = MagicMock(side_effect=fake_start)
            app.after = MagicMock(return_value="after-id")
            app.stop = MagicMock()
            ok = app.continue_watch(10)
            self.assertTrue(ok)
            app.start.assert_called_once_with(MODE_WATCH)
            self.assertIn("继续蹲守", app.state_var.get())
            # 找到 10 分钟定时回调并触发：仅当同一任务仍在跑时自动停止。
            timeout_calls = [c for c in app.after.call_args_list if c.args and c.args[0] == 600000]
            self.assertEqual(len(timeout_calls), 1)
            callback = timeout_calls[0].args[1]
            callback()
            app.stop.assert_called_once()
            self.assertIn("已自动停止", app.state_var.get())
        finally:
            _cleanup(app)


if __name__ == "__main__":
    unittest.main()
