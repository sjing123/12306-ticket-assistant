# -*- coding: utf-8 -*-
"""单实例锁与同行人防重复的桌面层回归。"""
from __future__ import annotations

import os
import sys
import tempfile
import tkinter as tk
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

# 测试隔离：App() 的日志和遥测绝不能写入真实用户的 cache/logs 或 telemetry。
os.environ["TICKET12306_LOG_DIR"] = tempfile.mkdtemp(prefix="ticket12306_test_logs_")
os.environ["TICKET12306_TELEMETRY"] = "0"

import app as app_module  # noqa: E402
from domain import (  # noqa: E402
    MODE_BUY, OUTCOME_ORDERED, OUTCOME_STOPPED, OUTCOME_UNCERTAIN,
    RunOutcome, RunnerJob, TripTarget,
)
from single_instance import SingleInstanceLock, activate_existing_window  # noqa: E402
from app import App as DesktopApp  # noqa: E402
from tests.test_account_start_isolation import make_job, make_start_app  # noqa: E402


DATE = "2027-01-07"


def _tk_available() -> bool:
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


def _job(account, trains=("G1",), seats=("一等座",), passengers=("张三",),
         depart=("06:00", "12:00"), arrive=("08:00", "14:00"), date=DATE):
    target = TripTarget(
        "张家界", "长沙", "DYQ", "CSQ", date,
        trains=tuple(trains), seats=tuple(seats), passengers=tuple(passengers),
        depart_from=depart[0], depart_to=depart[1],
        arrive_from=arrive[0], arrive_to=arrive[1],
    )
    return RunnerJob(account, "cookie-" + account, target, MODE_BUY)


@unittest.skipUnless(sys.platform.startswith("win"), "Windows named mutex")
class SingleInstanceLockTest(unittest.TestCase):
    def test_window_title_includes_version(self):
        from pathlib import Path
        import app as app_module
        from single_instance import WINDOW_TITLE
        version = (Path(__file__).resolve().parent.parent / "VERSION").read_text(encoding="utf-8").strip()
        self.assertEqual(app_module.APP_TITLE, "%s v%s" % (WINDOW_TITLE, version))

    def test_instance_identity_matches_profile(self):
        from profile_config import IS_PUBLIC
        from single_instance import DEFAULT_MUTEX_NAME, WINDOW_TITLE
        if IS_PUBLIC:
            self.assertEqual(
                DEFAULT_MUTEX_NAME, "Local\\12306TicketAssistant.Public.Desktop.SingleInstance",
            )
            self.assertEqual(WINDOW_TITLE, "12306 选票助手（公开版）")
        else:
            self.assertEqual(
                DEFAULT_MUTEX_NAME, "Local\\12306TicketAssistant.Desktop.SingleInstance",
            )
            self.assertEqual(WINDOW_TITLE, "12306 选票助手")

    def test_activation_event_roundtrip(self):
        from single_instance import consume_activation_request, signal_activation
        title = "TicketActivateTest-" + uuid.uuid4().hex
        # 首次 consume 会创建本进程内的自动复位事件并立即返回 False。
        self.assertFalse(consume_activation_request(title))
        self.assertTrue(signal_activation(title))
        self.assertTrue(consume_activation_request(title))
        self.assertFalse(consume_activation_request(title))

    def test_second_lock_same_name_is_denied_until_release(self):
        name = "Local\\Ticket12306Test-" + uuid.uuid4().hex
        first = SingleInstanceLock(name)
        second = SingleInstanceLock(name)
        try:
            self.assertTrue(first.acquire())
            self.assertTrue(first.acquired)
            self.assertFalse(second.acquire())
            self.assertFalse(second.acquired)
            first.release()
            self.assertTrue(second.acquire())
            self.assertTrue(second.acquired)
        finally:
            first.release()
            second.release()
        self.assertFalse(first.acquired)
        self.assertFalse(second.acquired)

    def test_activate_missing_window_returns_false_without_raising(self):
        self.assertFalse(activate_existing_window("不存在的窗口标题-" + uuid.uuid4().hex))

    def test_main_exits_without_creating_app_when_lock_held(self):
        with patch.object(app_module, "SingleInstanceLock") as lock_cls, \
                patch.object(app_module, "activate_existing_window") as activate, \
                patch.object(app_module, "App") as app_cls:
            lock = lock_cls.return_value
            lock.acquire.return_value = False
            app_module.main()
        activate.assert_called_once()
        app_cls.assert_not_called()
        lock.release.assert_not_called()

    def test_main_runs_app_and_releases_lock(self):
        with patch.object(app_module, "SingleInstanceLock") as lock_cls, \
                patch.object(app_module, "App") as app_cls, \
                patch.object(app_module, "activate_existing_window") as activate:
            lock = lock_cls.return_value
            lock.acquire.return_value = True
            fake_app = MagicMock()
            app_cls.return_value = fake_app
            app_module.main()
        app_cls.assert_called_once()
        fake_app.mainloop.assert_called_once()
        activate.assert_not_called()
        lock.release.assert_called_once()


@unittest.skipUnless(_tk_available(), "Tk display not available")
class DuplicateGuardUiTest(unittest.TestCase):
    def _conflicting_start_app(self):
        app = make_start_app(
            ["账号1", "账号2"],
            {"账号1": "有效", "账号2": "有效"},
            {"账号1": ["张三"], "账号2": ["张三"]},
        )

        def build(name, _mode, _base):
            if name == "账号1":
                return make_job("账号1").target
            return TripTarget(
                "张家界", "长沙", "DYQ", "CSQ", "2099-01-02",
                trains=("G2",), seats=("二等座",), passengers=("张三",),
                depart_from="10:00", depart_to="16:00",
                arrive_from="12:00", arrive_to="18:00",
            )

        app._build_target_for_account = build
        return app

    def test_start_cancelled_when_user_declines_conflict_prompt(self):
        app = self._conflicting_start_app()
        with patch.object(app_module, "TaskCoordinator") as coordinator_cls, \
                patch.object(app_module.messagebox, "askyesno", return_value=False) as ask:
            DesktopApp.start(app, MODE_BUY)
        ask.assert_called_once()
        self.assertEqual(ask.call_args.args[0], "同行人购票冲突提醒")
        coordinator_cls.assert_not_called()
        app._save_preferences.assert_not_called()
        app._reset_task_rows.assert_not_called()
        self.assertIn("未启动", app.state_var.value)
        logged = [call.args[0] for call in app.log.call_args_list]
        self.assertTrue(any("因同行人购票冲突取消启动" in line for line in logged))

    def test_start_continues_after_user_accepts_conflict_prompt(self):
        app = self._conflicting_start_app()
        coordinator = MagicMock()
        with patch.object(app_module, "TaskCoordinator", return_value=coordinator) as cls, \
                patch.object(app_module.messagebox, "askyesno", return_value=True) as ask:
            DesktopApp.start(app, MODE_BUY)
        ask.assert_called_once()
        cls.assert_called_once()
        self.assertEqual(len(cls.call_args.args[0]), 2)
        coordinator.start.assert_called_once()

    def test_confirm_startup_conflicts_no_dialog_when_clean(self):
        app = app_module.App()
        try:
            app.log = MagicMock()
            jobs = [_job("甲账号"), _job("乙账号", passengers=("李四",))]
            with patch.object(app_module.messagebox, "askyesno") as ask:
                self.assertTrue(app._confirm_startup_conflicts(jobs))
            ask.assert_not_called()
            app.log.assert_not_called()
        finally:
            _cleanup(app)

    def test_confirm_startup_conflicts_prompts_and_respects_cancel(self):
        app = app_module.App()
        try:
            app.log = MagicMock()
            jobs = [
                _job("甲账号", trains=("G1",), depart=("06:00", "10:00"), arrive=("08:00", "13:00")),
                _job("乙账号", trains=("G2",), seats=("二等座",),
                     depart=("09:00", "14:00"), arrive=("11:00", "18:00")),
            ]
            with patch.object(app_module.messagebox, "askyesno", return_value=False) as ask:
                self.assertFalse(app._confirm_startup_conflicts(jobs))
            ask.assert_called_once()
            title, text = ask.call_args.args[:2]
            self.assertEqual(title, "同行人购票冲突提醒")
            self.assertIn("张三", text)
            self.assertIn("甲账号", text)
            self.assertIn("乙账号", text)
            self.assertIn("是否仍然继续启动", text)
            logged = [c.args[0] for c in app.log.call_args_list]
            self.assertTrue(any("同行人购票冲突" in line for line in logged))
        finally:
            _cleanup(app)

    def test_ordered_linked_stop_marks_rows_and_overrides_stopped_reason(self):
        app = app_module.App()
        try:
            app._running = True
            jobs = [
                _job("甲账号", trains=("G1",)),
                _job("乙账号", trains=("G2",), seats=("二等座",),
                     depart=("10:00", "16:00"), arrive=("12:00", "18:00")),
                _job("丙账号", trains=("G3",), depart=("18:00", "22:00"), arrive=("20:00", "23:59")),
            ]
            app._remaining = 3
            app._outcomes = []
            app._announced_order_runs = set()
            app._linked_stop_reasons = {}
            app._reset_task_rows(jobs)
            fake_competition = MagicMock()
            fake_competition.stop_job.return_value = True
            app._competition = fake_competition
            first, second, third = jobs
            outcome = RunOutcome(
                OUTCOME_ORDERED, order_ids=("E123",), run_id=1, travel_date=DATE,
                depart_time="09:00", arrive_time="11:00", duration="02:00",
                train_code="G1",
            )
            with patch.object(app_module.messagebox, "showinfo") as showinfo:
                app._on_job_result(first, outcome)
            fake_competition.stop_job.assert_called_once_with(second.job_id)
            self.assertNotEqual(app.task_rows[second.job_id]["status"], "准备中")
            self.assertEqual(app.task_rows[third.job_id]["status"], "准备中")
            state = app.state_var.get()
            self.assertIn("已抢到票", state)
            self.assertIn("已联动停止冲突任务", state)
            self.assertIn("乙账号", state)
            self.assertIn(second.job_id, app._linked_stop_reasons)
            showinfo.assert_called_once()

            # 被联动停止的乙账号结果迟到时，状态与结果消息应显示“联动停止”而非“手动停止”。
            app._on_job_result(second, RunOutcome(OUTCOME_STOPPED, message="已手动停止该账号"))
            self.assertEqual(app.task_rows[second.job_id]["status"], "已停止")
            self.assertIn("联动停止", app.task_rows[second.job_id]["detail"])
            saved = next(
                item for job, item in app._outcomes if job.job_id == second.job_id
            )
            self.assertIn("成功购票", saved.message)
            self.assertNotIn("手动停止", saved.message)
            self.assertEqual(app._remaining, 1)
        finally:
            _cleanup(app)

    def test_uncertain_outcome_stops_conflicts_with_manual_check_reason(self):
        app = app_module.App()
        try:
            jobs = [
                _job("甲账号", trains=("G1",)),
                _job("乙账号", trains=("G2",), depart=("10:00", "16:00"), arrive=("12:00", "18:00")),
            ]
            app._reset_task_rows(jobs)
            fake_competition = MagicMock()
            fake_competition.stop_job.return_value = True
            app._competition = fake_competition
            app._remaining = 2
            app._outcomes = []
            app._announced_order_runs = set()
            app._linked_stop_reasons = {}
            first, second = jobs
            outcome = RunOutcome(
                OUTCOME_UNCERTAIN, run_id=7, message="待核对", travel_date=DATE,
                depart_time="09:00", arrive_time="11:00", duration="02:00",
            )
            app._on_job_result(first, outcome)
            fake_competition.stop_job.assert_called_once_with(second.job_id)
            self.assertIn("待核对", app._linked_stop_reasons[second.job_id])
        finally:
            _cleanup(app)


if __name__ == "__main__":
    unittest.main()
