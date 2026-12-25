# -*- coding: utf-8 -*-
"""支付闭环：通知配置保存、定时付款提醒持久化、下单成功推送文案。"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock

import yaml

from domain import NotifyConfig, RunnerJob, RuntimePolicy, TripTarget
from engine import AccountRunner, CommitGate, CriticalTracker
from notify import AsyncNotifier
from settings import read_notify_config, save_notify_config
from tests.test_task_controls_notify import CapturingNotifier


class NotifyConfigPersistenceTest(unittest.TestCase):
    def test_save_notify_config_roundtrip_preserves_other_runtime_settings(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "config.yaml")
            with open(path, "w", encoding="utf-8") as fh:
                yaml.safe_dump(
                    {"runtime": {"poll_interval": 4.0, "notify": {"bark_url": "old"}}},
                    fh, allow_unicode=True,
                )
            cfg = NotifyConfig(
                wecom_webhook="", serverchan_key="SCT_TEST",
                bark_url="https://api.day.app/test-key",
            )
            save_notify_config(path, cfg)
            loaded = read_notify_config(path)
            self.assertEqual(loaded.bark_url, "https://api.day.app/test-key")
            self.assertEqual(loaded.serverchan_key, "SCT_TEST")
            self.assertEqual(loaded.wecom_webhook, "")
            raw = yaml.safe_load(open(path, encoding="utf-8").read())
            self.assertEqual(raw["runtime"]["poll_interval"], 4.0)

    def test_async_notifier_reconfigure_enables_worker(self):
        notifier = AsyncNotifier(NotifyConfig())
        try:
            self.assertIsNone(notifier._thread)
            notifier.reconfigure(NotifyConfig(bark_url="https://api.day.app/test"))
            self.assertIsNotNone(notifier._thread)
            self.assertTrue(notifier.config.enabled)
        finally:
            notifier.close(wait=False, timeout=0.2)


class PaymentTimerPersistenceTest(unittest.TestCase):
    def test_future_timer_is_persisted_and_restored_after_restart(self):
        with tempfile.TemporaryDirectory() as td:
            store = os.path.join(td, "notify_timers.json")
            first = AsyncNotifier(
                NotifyConfig(), sender=lambda title, text: None, timer_store=store,
            )
            self.assertTrue(first.send_after(3600, "12306 付款提醒", "订单 E1 请付款"))
            first.close(wait=False, timeout=0.2)
            self.assertTrue(os.path.exists(store))
            payload = json.load(open(store, encoding="utf-8"))
            self.assertEqual(len(payload["timers"]), 1)
            self.assertEqual(payload["timers"][0]["title"], "12306 付款提醒")
            captured = []
            second = AsyncNotifier(
                NotifyConfig(), sender=lambda title, text: captured.append((title, text)),
                timer_store=store,
            )
            try:
                self.assertEqual(len(second._scheduled_records), 1)
                self.assertIn("E1", next(iter(second._scheduled_records.values()))["text"])
            finally:
                second.close(wait=False, timeout=0.2)

    def test_expired_timer_is_dropped_on_load(self):
        with tempfile.TemporaryDirectory() as td:
            store = os.path.join(td, "notify_timers.json")
            with open(store, "w", encoding="utf-8") as fh:
                json.dump({"schema": 1, "timers": [{
                    "id": "old", "due": time.time() - 30,
                    "title": "过期提醒", "text": "不应补发",
                }]}, fh)
            notifier = AsyncNotifier(
                NotifyConfig(), sender=lambda title, text: None, timer_store=store,
            )
            try:
                self.assertEqual(notifier._scheduled_records, {})
                payload = json.load(open(store, encoding="utf-8"))
                self.assertEqual(payload["timers"], [])
            finally:
                notifier.close(wait=False, timeout=0.2)

    def test_short_timer_fires_and_removes_persisted_record(self):
        with tempfile.TemporaryDirectory() as td:
            store = os.path.join(td, "notify_timers.json")
            delivered = []
            event = threading.Event()

            def sender(title, text):
                delivered.append((title, text))
                event.set()

            notifier = AsyncNotifier(NotifyConfig(), sender=sender, timer_store=store)
            try:
                self.assertTrue(notifier.send_after(0.05, "付款提醒", "测试"))
                self.assertTrue(event.wait(2.0))
                deadline = time.time() + 2.0
                while time.time() < deadline:
                    payload = json.load(open(store, encoding="utf-8"))
                    if payload["timers"] == []:
                        break
                    time.sleep(0.02)
                self.assertEqual(payload["timers"], [])
                self.assertEqual(delivered, [("付款提醒", "测试")])
            finally:
                notifier.close(wait=True, timeout=1.0)


class PaymentPushContentTest(unittest.TestCase):
    def test_order_success_push_has_clear_payment_deadline_and_steps(self):
        target = TripTarget(
            "北京南", "上海虹桥", "VNP", "AOH", "2099-01-02",
            trains=("G1",), seats=("二等座",), passengers=("张三",),
        )
        job = RunnerJob("账号A", "cookie", target, "buy")
        notifier = CapturingNotifier()
        runner = AccountRunner(
            job, RuntimePolicy(), notifier, MagicMock(), CommitGate(True),
            CriticalTracker(), threading.Event(),
        )
        runner._notify_order_success(["E20261220"], reconciled=False)
        title, text = notifier.sent[0]
        self.assertIn("已锁定座位", title)
        self.assertIn("30分钟内支付", title)
        self.assertIn("E20261220", text)
        self.assertIn("我的订单", text)
        self.assertIn("待支付", text)
        self.assertEqual([item[0] for item in notifier.delayed], [900])


if __name__ == "__main__":
    unittest.main()
