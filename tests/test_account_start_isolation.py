# -*- coding: utf-8 -*-
"""多账号隔离回归：失效/联系人缺失只跳过该账号，其他账号照常启动；运行中失效也不连带。"""
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import app as app_module
from app import App as DesktopApp
from domain import (
    MODE_BUY, MODE_WATCH, OUTCOME_AUTH, OUTCOME_ORDERED, RunnerJob, RuntimePolicy,
    RunOutcome, TripTarget,
)
from engine import TaskCoordinator
from state import OrderJournal
from tests.test_app_feedback import FakeVar
from tests.test_waitlist import DummyNotifier


def make_job(name, passengers=("张三",), mode=MODE_BUY):
    target = TripTarget(
        "长沙", "邵阳", "CSQ", "SYQ", "2099-01-02",
        seats=("二等座",), passengers=tuple(passengers),
    )
    return RunnerJob(name, "cookie-" + name, target, mode)


def make_start_app(chosen_names, statuses, contacts, passengers=None, build_errors=()):
    application = object.__new__(DesktopApp)
    application._is_busy = lambda: False
    application._competition = None
    application._chosen_accounts = lambda: [(n, "cookie-" + n) for n in chosen_names]
    application._preference_snapshot = lambda: {}
    passengers = passengers or {"账号1": ("张三",), "账号2": ("张三",)}

    def build(name, _mode, _base):
        if name in build_errors:
            raise ValueError("该账号绑定行程无效")
        return make_job(name, passengers[name]).target

    application._build_target_for_account = build
    application.interval_var = FakeVar("4")
    application.success_policy_var = FakeVar("同行程内成功停止")
    application.max_orders_var = FakeVar("0")
    application.account_status = dict(statuses)
    application.account_contacts = dict(contacts)
    application._save_preferences = MagicMock()
    application.notifier = SimpleNamespace(send=MagicMock())
    application.journal = MagicMock()
    application.events = SimpleNamespace(put=MagicMock())
    application._reset_task_rows = MagicMock()
    application._set_running = MagicMock()
    application.state_var = FakeVar()
    application.log = MagicMock()
    application._show_page = MagicMock()
    return application


class StartIsolationTest(unittest.TestCase):
    def test_one_invalid_account_is_skipped_while_valid_account_starts(self):
        app = make_start_app(
            ["账号1", "账号2"],
            {"账号1": "有效", "账号2": "失效"},
            {"账号1": ["张三"], "账号2": []},
        )
        coordinator = MagicMock()
        with patch.object(app_module, "TaskCoordinator", return_value=coordinator) as cls, \
                patch.object(app_module.messagebox, "showwarning") as warning, \
                patch.object(app_module.messagebox, "showinfo"):
            DesktopApp.start(app, MODE_BUY)
        warning.assert_not_called()
        jobs = cls.call_args.args[0]
        self.assertEqual([job.account_name for job in jobs], ["账号1"])
        self.assertEqual(app._remaining, 1)
        coordinator.start.assert_called_once()
        app._reset_task_rows.assert_called_once()
        self.assertIn("已跳过账号：账号2", app.state_var.value)
        messages = [call.args[0] for call in app.log.call_args_list]
        self.assertTrue(any("已单独跳过不可用账号" in text and "账号「账号2」" in text for text in messages))
        self.assertTrue(any("开始抢票：1 个账号" in text for text in messages))

    def test_only_chosen_valid_account_runs_even_if_other_stored_account_invalid(self):
        app = make_start_app(
            ["账号1"], {"账号1": "有效", "账号2": "失效"},
            {"账号1": ["张三"], "账号2": []},
        )
        coordinator = MagicMock()
        with patch.object(app_module, "TaskCoordinator", return_value=coordinator) as cls, \
                patch.object(app_module.messagebox, "showwarning") as warning:
            DesktopApp.start(app, MODE_BUY)
        warning.assert_not_called()
        self.assertEqual([job.account_name for job in cls.call_args.args[0]], ["账号1"])
        self.assertNotIn("已跳过", app.state_var.value)
        self.assertEqual(app._remaining, 1)

    def test_missing_passenger_only_skips_that_account(self):
        app = make_start_app(
            ["账号1", "账号2"],
            {"账号1": "有效", "账号2": "有效"},
            {"账号1": ["张三"], "账号2": ["李四"]},
        )
        coordinator = MagicMock()
        with patch.object(app_module, "TaskCoordinator", return_value=coordinator) as cls:
            DesktopApp.start(app, MODE_BUY)
        self.assertEqual([job.account_name for job in cls.call_args.args[0]], ["账号1"])
        self.assertIn("已跳过账号：账号2", app.state_var.value)
        messages = [call.args[0] for call in app.log.call_args_list]
        self.assertTrue(any("联系人中没有所选乘车人：张三" in text for text in messages))

    def test_invalid_bound_target_skips_only_that_account(self):
        app = make_start_app(
            ["账号1", "账号2"],
            {"账号1": "有效", "账号2": "有效"},
            {"账号1": ["张三"], "账号2": ["张三"]},
            build_errors={"账号2"},
        )
        coordinator = MagicMock()
        with patch.object(app_module, "TaskCoordinator", return_value=coordinator) as cls:
            DesktopApp.start(app, MODE_BUY)
        self.assertEqual([job.account_name for job in cls.call_args.args[0]], ["账号1"])
        self.assertIn("已跳过账号：账号2", app.state_var.value)

    def test_all_chosen_invalid_stops_cleanly_and_lists_each_reason(self):
        app = make_start_app(
            ["账号1", "账号2"],
            {"账号1": "失效", "账号2": "检查失败"},
            {"账号1": [], "账号2": []},
        )
        with patch.object(app_module, "TaskCoordinator") as cls, \
                patch.object(app_module.messagebox, "showwarning") as warning:
            DesktopApp.start(app, MODE_BUY)
        cls.assert_not_called()
        warning.assert_called_once()
        self.assertEqual(warning.call_args.args[0], "没有可运行的账号")
        body = warning.call_args.args[1]
        self.assertIn("账号「账号1」", body)
        self.assertIn("失效", body)
        self.assertIn("账号「账号2」", body)
        self.assertIn("检查失败", body)
        self.assertTrue(app.state_var.value.startswith("未开始"))
        app._reset_task_rows.assert_not_called()

    def test_watch_mode_still_allows_all_chosen_accounts(self):
        app = make_start_app(
            ["账号1", "账号2"],
            {"账号1": "失效", "账号2": "检查失败"},
            {"账号1": [], "账号2": []},
        )
        jobs = [make_job("账号1", mode=MODE_WATCH), make_job("账号2", mode=MODE_WATCH)]
        runnable, skipped = app._partition_jobs_for_start(jobs)
        self.assertEqual([job.account_name for job in runnable], ["账号1", "账号2"])
        self.assertEqual(skipped, [])


class RuntimeIsolationTest(unittest.TestCase):
    def test_auth_failure_of_one_account_does_not_stop_other_account(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        journal = OrderJournal(os.path.join(tmp.name, "orders.db"))
        jobs = [make_job("账号1"), make_job("账号2")]

        class FakeRunner:
            def __init__(self, job, *_args, **_kwargs):
                self.job = job

            def run(self):
                if self.job.account_name == "账号2":
                    return RunOutcome(OUTCOME_AUTH, message="登录态失效")
                return RunOutcome(OUTCOME_ORDERED, order_ids=("E_VALID",), run_id=1)

        with patch("engine.AccountRunner", FakeRunner):
            coordinator = TaskCoordinator(
                jobs, RuntimePolicy(poll_interval=0.01, jitter=0.0), DummyNotifier(), journal,
                success_policy="group", max_orders=0,
            )
            coordinator.start()
            self.assertTrue(coordinator._completed.wait(2.0))
        pairs = {job.account_name: outcome.kind for job, outcome in coordinator.result_pairs()}
        self.assertEqual(pairs, {"账号1": OUTCOME_ORDERED, "账号2": OUTCOME_AUTH})


if __name__ == "__main__":
    unittest.main()
