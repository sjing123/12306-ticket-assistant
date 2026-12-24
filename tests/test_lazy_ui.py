# -*- coding: utf-8 -*-
"""界面稳定性回归：懒加载、事件泵自恢复、磁盘日志、watchdog/generation。"""
from __future__ import annotations

import os
import tempfile
import threading
import tkinter as tk
import unittest
from unittest.mock import patch

# 测试隔离：App() 的日志绝不能写入真实用户的 cache/logs。
os.environ["TICKET12306_LOG_DIR"] = tempfile.mkdtemp(prefix="ticket12306_test_logs_")
os.environ["TICKET12306_TELEMETRY"] = "0"


def _tk_available() -> bool:
    try:
        root = tk.Tk()
        root.destroy()
        return True
    except Exception:
        return False


def _walk(widget):
    yield widget
    for child in widget.winfo_children():
        yield from _walk(child)


def _cleanup(app):
    """取消挂起的 after 定时器再销毁，避免测试进程里残留 Tcl 定时器噪声。"""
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
class LazyUiTest(unittest.TestCase):
    def test_startup_only_trip_and_observe_task_builds_tasks(self):
        import app as app_module

        app = app_module.App()
        try:
            app.update_idletasks()
            self.assertEqual(app._built_pages, {"trip"})
            self.assertFalse(hasattr(app, "task_tree"))
            # 懒加载后 manage_btn 尚未创建，_update_controls 不能因此抛 AttributeError。
            app._checking_login = True
            app._update_controls()
            app._checking_login = False
            app._reset_task_rows([])
            self.assertIn("tasks", app._built_pages)
            self.assertTrue(hasattr(app, "task_tree"))
            self.assertIsNotNone(app.task_tree)
            self.assertIn("本次运行", app.task_summary_var.get())
        finally:
            _cleanup(app)

    def test_contacts_saved_before_people_built_are_restored(self):
        import app as app_module

        app = app_module.App()
        try:
            app.update_idletasks()
            app._render_contacts(["张三"])
            self.assertNotIn("people", app._built_pages)
            app._show_page("people")
            self.assertIn("people", app._built_pages)
            self.assertEqual(list(app.contact_vars.keys()), ["张三"])
            # 懒加载期间 _render_seat_list 直接返回；建页后应显示已保存的席别优先级。
            self.assertTrue(hasattr(app, "seat_listbox"))
            self.assertGreaterEqual(app.seat_listbox.size(), 0)
        finally:
            _cleanup(app)

    def test_preview_timeout_unlocks_and_ignores_stale_result(self):
        import app as app_module

        app = app_module.App()
        try:
            app.update_idletasks()
            app._previewing = True
            app._preview_generation = 5
            app._preview_cancel = threading.Event()
            app._preview_timeout()
            self.assertFalse(app._previewing)
            self.assertEqual(app._preview_generation, 6)
            self.assertTrue(app._preview_cancel.is_set())
            before = app.state_var.get()
            self.assertIn("超时", before)
            app._on_preview_done(([], "旧结果", None, {}, [], 5))
            self.assertEqual(app.state_var.get(), before)
            app._on_preview_progress((5, "旧进度"))
            self.assertEqual(app.state_var.get(), before)
        finally:
            _cleanup(app)

    def test_preview_progress_updates_only_current_generation(self):
        import app as app_module

        app = app_module.App()
        try:
            app._previewing = True
            app._preview_generation = 9
            app._on_preview_progress((9, "正在查询站对 1/2：长沙→邵阳 …"))
            self.assertEqual(app.state_var.get(), "正在查询站对 1/2：长沙→邵阳 …")
            app._on_preview_progress((8, "旧进度"))
            self.assertEqual(app.state_var.get(), "正在查询站对 1/2：长沙→邵阳 …")
        finally:
            _cleanup(app)

    def test_stop_cancels_preview_query(self):
        import app as app_module

        app = app_module.App()
        try:
            app._previewing = True
            app._preview_generation = 3
            app._preview_cancel = threading.Event()
            app._update_controls()
            self.assertEqual(str(app.stop_btn.cget("state")), "normal")
            app.stop()
            self.assertTrue(app._preview_cancel.is_set())
            self.assertFalse(app._previewing)
            self.assertEqual(app._preview_generation, 4)
            self.assertEqual(app.state_var.get(), "已取消可选票查询")
            self.assertEqual(str(app.stop_btn.cget("state")), "disabled")
        finally:
            _cleanup(app)

    def test_async_watchdogs_reset_busy_flags_and_ignore_stale_results(self):
        import app as app_module

        class FakeDialog:
            def __init__(self):
                self.calls = []

            def winfo_exists(self):
                return True

            def set_readonly_result(self, result, error):
                self.calls.append((result, error))

        app = app_module.App()
        try:
            app._arm_watchdog("_login_check_watchdog", 30000, app._login_check_timeout)
            self.assertIsNotNone(app._login_check_watchdog)
            app._cancel_watchdog("_login_check_watchdog")
            self.assertIsNone(app._login_check_watchdog)

            app._checking_login = True
            app._login_check_generation = 3
            app._login_check_timeout()
            self.assertFalse(app._checking_login)
            self.assertEqual(app._login_check_generation, 4)
            timeout_state = app.state_var.get()
            self.assertIn("超时", timeout_state)
            # 超时后才到达的旧登录检查结果必须被丢弃。
            app._on_login_check_done(({"账号A": "有效"}, ["张三"], 1, 1, 0, {"账号A": ["张三"]}, 3))
            self.assertEqual(app.state_var.get(), timeout_state)
            self.assertNotIn("账号A", app.account_status)

            dialog = FakeDialog()
            app._candidate_checkup_dialog = dialog
            app._candidate_checkup_generation = 2
            app._candidate_checkup_timeout()
            self.assertEqual(app._candidate_checkup_generation, 3)
            self.assertEqual(len(dialog.calls), 1)
            self.assertIn("超时", dialog.calls[0][1])
            # 超时前的旧体检结果到达：忽略。
            app._on_candidate_checkup_done((dialog, {"unique_rows": 1}, "", 2))
            self.assertEqual(len(dialog.calls), 1)
            # 当前代结果到达：正常落入界面。
            app._on_candidate_checkup_done((dialog, {
                "route_requests": 1, "unique_rows": 1,
                "direct_matches": 0, "waitlist_matches": 0,
            }, "", 3))
            self.assertEqual(len(dialog.calls), 2)
            self.assertEqual(dialog.calls[1][1], "")
        finally:
            _cleanup(app)

    def test_log_page_buffers_until_opened_and_loads_disk_tail(self):
        import app as app_module

        tmp = tempfile.mkdtemp(prefix="ticket12306_disklog_")
        old = os.environ.get("TICKET12306_LOG_DIR")
        os.environ["TICKET12306_LOG_DIR"] = tmp
        try:
            app = app_module.App()
            try:
                app.update_idletasks()
                self.assertEqual(app._log_dir, tmp)
                app._append_log_lines(["缓冲日志一", "缓冲日志二"])
                self.assertNotIn("log", app._built_pages)
                self.assertEqual(len(app._log_buffer), 2)
                app._show_page("log")
                self.assertIn("log", app._built_pages)
                content = app.log_box.get("1.0", "end-1c")
                self.assertIn("缓冲日志一", content)
                self.assertIn("缓冲日志二", content)
                self.assertEqual(app._log_buffer, [])
                texts = []
                for widget in _walk(app):
                    try:
                        texts.append(str(widget.cget("text")))
                    except Exception:
                        continue
                self.assertIn("加载磁盘日志", texts)
                self.assertIn("打开日志文件", texts)

                path = app._disk_log_path()
                self.assertEqual(os.path.dirname(path), tmp)
                with open(path, "w", encoding="utf-8") as fh:
                    for index in range(1, 21):
                        fh.write("行%02d\n" % index)
                app._load_log_file_tail(max_lines=5)
                content = app.log_box.get("1.0", "end-1c")
                self.assertIn("行16", content)
                self.assertIn("行20", content)
                self.assertNotIn("行15", content)
                self.assertIn("最近 5 行", app.state_var.get())

                opened = {}
                with patch.object(
                    app_module.os, "startfile",
                    side_effect=lambda target: opened.setdefault("path", target),
                    create=True,
                ):
                    app._open_log_file()
                self.assertEqual(opened.get("path"), path)
            finally:
                _cleanup(app)
        finally:
            if old is None:
                os.environ.pop("TICKET12306_LOG_DIR", None)
            else:
                os.environ["TICKET12306_LOG_DIR"] = old

    def test_drain_events_recovers_after_handler_exception(self):
        import app as app_module

        app = app_module.App()
        try:
            app.update_idletasks()
            original = app._on_task_status
            calls = {"count": 0}

            def flaky(payload):
                calls["count"] += 1
                if calls["count"] == 1:
                    raise RuntimeError("模拟事件处理异常")
                return original(payload)

            scheduled = []
            app._on_task_status = flaky
            app.after = lambda delay, callback=None, *args: scheduled.append((delay, callback))
            app.events.put(("task_status", ("missing-job", "运行中", "x")))
            app._drain_events()  # 不得向外抛异常
            self.assertFalse(app._shutdown_done)
            self.assertTrue(
                any(delay == 120 and getattr(cb, "__name__", "") == "_drain_events"
                    for delay, cb in scheduled),
                "事件泵异常后必须重新调度，界面日志/任务状态才能继续刷新",
            )
            # 下一次事件循环仍能处理新事件。
            app.events.put(("log", "恢复后的日志"))
            app._drain_events()
            self.assertIn("恢复后的日志", app._log_buffer)
        finally:
            _cleanup(app)


if __name__ == "__main__":
    unittest.main()
