# -*- coding: utf-8 -*-
"""全局闸门、任务成功策略、结果通知和付款提醒。"""
from __future__ import annotations

import threading
import time
import unittest
import os
import tempfile
from unittest.mock import patch

from app import load_ui_preferences, save_ui_preferences
from domain import (
    MODE_BUY, NotifyConfig, OUTCOME_AUTH, OUTCOME_ORDERED, OUTCOME_UNCERTAIN,
    RunOutcome, RunnerJob, RuntimePolicy, SUCCESS_STOP_ALL, SUCCESS_STOP_GROUP,
    SUCCESS_STOP_NONE, TripTarget,
)
from engine import (
    AccountRunner, CommitGate, CompositeCommitGate, Competition, CriticalTracker,
    TaskCoordinator, _outcome_status_text,
)
from notify import AsyncNotifier
from errors import ConfigError
from settings import parse_runtime


class CapturingNotifier:
    def __init__(self):
        self.sent = []
        self.delayed = []

    def send(self, title, text):
        self.sent.append((title, text))
        return True

    def send_after(self, delay, title, text):
        self.delayed.append((delay, title, text))
        return True


class GateAndPolicyTest(unittest.TestCase):
    def setUp(self):
        self.target_a = TripTarget("北京南", "上海虹桥", "VNP", "AOH", "2099-01-02", passengers=("张三",))
        self.target_b = TripTarget("北京西", "广州南", "BXP", "IZQ", "2099-01-02", passengers=("李四",))

    def test_commit_gate_allows_configured_number_of_orders_then_blocks(self):
        gate = CommitGate(True, max_orders=2)
        self.assertTrue(gate.acquire("A"))
        gate.mark_ordered("A")
        self.assertEqual(gate.status, "open")
        self.assertEqual(gate.ordered_count, 1)
        self.assertTrue(gate.acquire("B"))
        gate.mark_ordered("B")
        self.assertEqual(gate.ordered_count, 2)
        self.assertEqual(gate.status, "won")
        self.assertFalse(gate.acquire("C"))

    def test_global_budget_gate_blocks_confirmation_from_other_group(self):
        shared = CommitGate(True, max_orders=1)
        first = CompositeCommitGate(CommitGate(True), shared)
        second = CompositeCommitGate(CommitGate(True), shared)
        self.assertTrue(first.acquire("账号A"))
        self.assertFalse(second.acquire("账号B"))
        first.mark_ordered("账号A")
        self.assertEqual(shared.ordered_count, 1)
        self.assertEqual(second.status, "won")
        self.assertFalse(second.acquire("账号B"))

    def test_task_coordinator_policy_mapping(self):
        created = []

        class FakeCompetition:
            def __init__(self, jobs, policy, notifier, journal, *, stop_on_success=True,
                         global_gate=None, on_result=None, on_status=None,
                         on_complete=None, session_factory=None):
                self.jobs = list(jobs)
                self.stop_on_success = stop_on_success
                self.global_gate = global_gate
                created.append(self)

        jobs = [
            RunnerJob("账号A", "ca", self.target_a, MODE_BUY),
            RunnerJob("账号B", "cb", self.target_b, MODE_BUY),
        ]
        with patch("engine.Competition", FakeCompetition):
            group = TaskCoordinator(jobs, RuntimePolicy(), object(), object())
            stop_all = TaskCoordinator(
                jobs, RuntimePolicy(), object(), object(), success_policy=SUCCESS_STOP_ALL
            )
            limited = TaskCoordinator(
                jobs, RuntimePolicy(), object(), object(),
                success_policy=SUCCESS_STOP_GROUP, max_orders=2,
            )
            none = TaskCoordinator(
                jobs, RuntimePolicy(), object(), object(), success_policy=SUCCESS_STOP_NONE
            )
        self.assertTrue(all(item.stop_on_success for item in created[:2]))
        self.assertIsNone(group.global_gate)
        self.assertIsNotNone(stop_all.global_gate)
        self.assertEqual(stop_all.global_gate.max_orders, 1)
        self.assertEqual(limited.global_gate.max_orders, 2)
        self.assertIsNone(none.global_gate)
        self.assertTrue(all(not item.stop_on_success for item in created[-2:]))
        with self.assertRaises(ValueError):
            TaskCoordinator(jobs, RuntimePolicy(), object(), object(), success_policy="bad")
        with self.assertRaises(ValueError):
            TaskCoordinator(jobs, RuntimePolicy(), object(), object(), max_orders=-1)

    def test_runtime_config_parses_and_validates_success_policy(self):
        policy, _ = parse_runtime({"success_policy": "all", "max_orders": 2})
        self.assertEqual(policy.success_policy, "all")
        self.assertEqual(policy.max_orders, 2)
        with self.assertRaises(ConfigError):
            parse_runtime({"success_policy": "invalid"})
        with self.assertRaises(ConfigError):
            parse_runtime({"max_orders": -1})

    def test_ui_preferences_migrate_old_stop_toggle_and_save_policy(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "ui_preferences.json")
            save_ui_preferences({"stop_on_success": False}, path)
            old = load_ui_preferences(path)
            self.assertEqual(old["success_policy"], SUCCESS_STOP_NONE)
            save_ui_preferences({
                "success_policy": "all", "max_orders": 3, "stop_on_success": True,
            }, path)
            new = load_ui_preferences(path)
            self.assertEqual(new["success_policy"], "all")
            self.assertEqual(new["max_orders"], 3)


class NotificationEnhancementTest(unittest.TestCase):
    def setUp(self):
        self.target = TripTarget(
            "北京南", "上海虹桥", "VNP", "AOH", "2099-01-02",
            trains=("G1",), seats=("二等座",), passengers=("张三", "李四"),
        )
        self.job = RunnerJob("账号A", "cookie", self.target, MODE_BUY)

    def test_order_success_includes_route_and_schedules_payment_reminders(self):
        notifier = CapturingNotifier()
        runner = AccountRunner(
            self.job, RuntimePolicy(), notifier, object(), CommitGate(True),
            CriticalTracker(), threading.Event(),
        )
        runner._notify_order_success(["E123456"], reconciled=False)
        self.assertEqual(len(notifier.sent), 1)
        title, text = notifier.sent[0]
        self.assertIn("已锁定座位", title)
        self.assertIn("北京南→上海虹桥", text)
        self.assertIn("乘车人：2 位", text)
        self.assertIn("E123456", text)
        self.assertEqual([item[0] for item in notifier.delayed], [600, 1200, 1500])
        self.assertTrue(all(item[1] == "12306 付款提醒" for item in notifier.delayed))

        notifier.delayed.clear()
        runner._notify_order_success(["E123456"], reconciled=True)
        self.assertEqual(notifier.delayed, [])

    def test_final_outcomes_emit_auth_and_uncertain_notifications(self):
        notifier = CapturingNotifier()
        competition = Competition(
            [self.job], RuntimePolicy(), notifier, object(), stop_on_success=False,
        )
        competition._notify_outcome(
            self.job, RunOutcome(OUTCOME_AUTH, message="expired"),
        )
        competition._notify_outcome(
            self.job, RunOutcome(OUTCOME_UNCERTAIN, run_id=7, message="timeout"),
        )
        self.assertEqual([title for title, _ in notifier.sent], [
            "12306 登录态失效", "12306 订单待核对",
        ])
        self.assertIn("账号A", notifier.sent[0][1])
        self.assertIn("#7", notifier.sent[1][1])

    def test_task_summary_sent_for_multiple_accounts(self):
        notifier = CapturingNotifier()
        job_b = RunnerJob("账号B", "cookie-b", self.target, MODE_BUY)
        coordinator = TaskCoordinator(
            [self.job, job_b], RuntimePolicy(), notifier, object(),
            success_policy=SUCCESS_STOP_NONE,
        )
        coordinator._notify_summary([
            (self.job, RunOutcome(OUTCOME_ORDERED, order_ids=("E1",))),
            (job_b, RunOutcome(OUTCOME_AUTH, message="expired")),
        ])
        self.assertEqual(len(notifier.sent), 1)
        title, text = notifier.sent[0]
        self.assertEqual(title, "12306 任务汇总")
        self.assertIn("成功下单 1", text)
        self.assertIn("登录失效 1", text)
        self.assertIn("账号A", text)
        self.assertIn("账号B", text)

    def test_async_notifier_send_after_delivers_message(self):
        delivered = []
        event = threading.Event()

        def sender(title, text):
            delivered.append((title, text))
            event.set()

        notifier = AsyncNotifier(NotifyConfig(), sender=sender)
        try:
            self.assertTrue(notifier.send_after(0.05, "提醒", "测试延迟通知"))
            self.assertTrue(event.wait(2.0))
            self.assertEqual(delivered, [("提醒", "测试延迟通知")])
        finally:
            notifier.close(wait=True, timeout=2.0)

    def test_terminal_outcome_labels(self):
        self.assertEqual(_outcome_status_text(RunOutcome(OUTCOME_ORDERED)), "已下单")
        self.assertEqual(_outcome_status_text(RunOutcome(OUTCOME_AUTH)), "登录失效")
        self.assertEqual(_outcome_status_text(RunOutcome(OUTCOME_UNCERTAIN)), "待核对")


if __name__ == "__main__":
    unittest.main()
