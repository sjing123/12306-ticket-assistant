# -*- coding: utf-8 -*-
"""桌面反馈回归：账号成功立即提示、按账号校验乘车人。"""
import unittest
from unittest.mock import patch

import app as app_module
from app import App as DesktopApp
from domain import (
    MODE_BUY, MODE_WATCH, OUTCOME_ORDERED, RunnerJob, RunOutcome, TripTarget,
)


class FakeVar:
    def __init__(self, value=""):
        self.value = value

    def set(self, value):
        self.value = value

    def get(self):
        return self.value


def make_job(account="账号2", mode=MODE_BUY, passengers=("张三", "李四", "王五")):
    target = TripTarget(
        "长沙", "邵阳", "CSQ", "SYQ", "2026-12-31",
        seats=("二等座",), passengers=tuple(passengers),
    )
    return RunnerJob(account, "cookie", target, mode)


def make_bare_app():
    application = object.__new__(DesktopApp)
    application._outcomes = []
    application._announced_order_runs = set()
    application._remaining = 0
    application._stop_requested = False
    application._competition = None
    application._run_mode = "buy"
    application._close_when_done = False
    application.account_status = {}
    application.state_var = FakeVar()
    application._set_running = lambda running: None
    application._refresh_task_summary = lambda final: None
    return application


class ImmediateSuccessFeedbackTest(unittest.TestCase):
    def test_first_account_success_updates_status_and_prompts_while_other_running(self):
        application = make_bare_app()
        application._remaining = 2
        job = make_job()
        outcome = RunOutcome(OUTCOME_ORDERED, order_ids=("EK22982634",), run_id=6)
        with patch.object(app_module.messagebox, "showinfo") as showinfo:
            application._on_job_result(job, outcome)
        self.assertEqual(application._remaining, 1)
        self.assertIn("账号「账号2」已抢到票", application.state_var.value)
        self.assertIn("EK22982634", application.state_var.value)
        self.assertIn("30 分钟内支付", application.state_var.value)
        self.assertIn("其他账号按当前成功策略处理", application.state_var.value)
        showinfo.assert_called_once()
        self.assertEqual(showinfo.call_args.args[0], "抢票成功")
        self.assertIn("账号「账号2」", showinfo.call_args.args[1])
        self.assertIn("30 分钟内", showinfo.call_args.args[1])

    def test_each_account_prompts_once_and_final_summary_does_not_repeat_popup(self):
        application = make_bare_app()
        application._remaining = 2
        first = RunOutcome(OUTCOME_ORDERED, order_ids=("E100",), run_id=1)
        second = RunOutcome(OUTCOME_ORDERED, order_ids=("E200",), run_id=2)
        with patch.object(app_module.messagebox, "showinfo") as showinfo:
            application._on_job_result(make_job("账号A"), first)
            application._on_job_result(make_job("账号B"), second)
        self.assertEqual(showinfo.call_count, 2)
        self.assertIn("E100", showinfo.call_args_list[0].args[1])
        self.assertIn("E200", showinfo.call_args_list[1].args[1])
        self.assertEqual(application._remaining, 0)
        self.assertEqual(application.state_var.value, "本轮结束：已锁定 2 个订单（30 分钟内支付）")

    def test_duplicate_result_for_same_run_is_not_announced_twice(self):
        application = make_bare_app()
        application._remaining = 3
        job = make_job()
        outcome = RunOutcome(OUTCOME_ORDERED, order_ids=("E100",), run_id=7)
        with patch.object(app_module.messagebox, "showinfo") as showinfo:
            application._announce_order_success(job, outcome)
            application._announce_order_success(job, outcome)
        showinfo.assert_called_once()


class PassengerAccountValidationTest(unittest.TestCase):
    def test_all_selected_passengers_present_for_that_account(self):
        application = make_bare_app()
        application.account_status = {"账号2": "有效"}
        application.account_contacts = {"账号2": ["张三", "李四", "王五"]}
        self.assertEqual(application._contact_problems_for_jobs([make_job("账号2")]), [])

    def test_missing_passenger_is_reported_with_account_and_name(self):
        application = make_bare_app()
        application.account_status = {"账号1": "有效"}
        application.account_contacts = {"账号1": ["张三", "李四"]}
        problems = application._contact_problems_for_jobs([
            make_job("账号1", passengers=("张三", "李四", "王五")),
        ])
        self.assertEqual(len(problems), 1)
        self.assertIn("账号「账号1」", problems[0])
        self.assertIn("王五", problems[0])
        self.assertNotIn("张三", problems[0])

    def test_unchecked_or_failed_login_blocks_purchase_until_rechecked(self):
        application = make_bare_app()
        application.account_status = {"账号1": "检查失败"}
        application.account_contacts = {"账号1": []}
        problems = application._contact_problems_for_jobs([make_job("账号1")])
        self.assertEqual(len(problems), 1)
        self.assertIn("尚未通过登录/联系人检查", problems[0])
        self.assertIn("检查失败", problems[0])
        application.account_status = {}
        application.account_contacts = {}
        problems = application._contact_problems_for_jobs([make_job("账号9")])
        self.assertIn("未检查", problems[0])

    def test_watch_mode_does_not_require_passenger_validation(self):
        application = make_bare_app()
        application.account_status = {"账号1": "检查失败"}
        application.account_contacts = {"账号1": []}
        jobs = [make_job("账号1", mode=MODE_WATCH)]
        self.assertEqual(application._contact_problems_for_jobs(jobs), [])


if __name__ == "__main__":
    unittest.main()
