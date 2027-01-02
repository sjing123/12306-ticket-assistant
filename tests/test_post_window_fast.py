# -*- coding: utf-8 -*-
"""开售后捡漏缓速档（路线 P1-4 / P2-1）：默认关闭；可配置；计划预览显示额外查询数。"""
from __future__ import annotations

import os
import tempfile
import tkinter as tk
import time
import unittest

from domain import MODE_SALE, RunnerJob, RuntimePolicy, TripTarget
from engine import AccountRunner, CommitGate, CriticalTracker
from server_clock import sale_start_datetime
from settings import parse_runtime
from state import OrderJournal


class _Notifier:
    def send(self, title, text):
        return True


class _Session:
    background_interval = 0.5

    def close(self):
        pass


class _Clock:
    def __init__(self, current):
        self.current = current
        self.offset = 0.0
        self.synced = True
        self.roundtrip = 0.0
        self.uncertainty = 0.0

    def now(self):
        return self.current


class _Stop:
    def __init__(self, clock):
        self.clock = clock

    def is_set(self):
        return False

    def wait(self, timeout):
        self.clock.current += timeout
        return False


def _tk_available():
    try:
        root = tk.Tk()
        root.destroy()
        return True
    except Exception:
        return False


class PostWindowPolicyTest(unittest.TestCase):
    def test_settings_default_off_and_parse_enabled(self):
        policy, _notify = parse_runtime({})
        self.assertEqual(policy.post_window_fast_seconds, 0.0)
        self.assertEqual(policy.post_window_interval, 2.0)
        policy, _notify = parse_runtime({
            "post_window_fast_seconds": 300, "post_window_interval": 2.0,
        })
        self.assertEqual(policy.post_window_fast_seconds, 300.0)
        self.assertEqual(policy.post_window_interval, 2.0)
        from errors import ConfigError
        with self.assertRaises(ConfigError):
            parse_runtime({"post_window_fast_seconds": 601})
        with self.assertRaises(ConfigError):
            parse_runtime({"post_window_interval": 0.1})


class PostWindowEngineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.journal = OrderJournal(os.path.join(self.tmp.name, "orders.db"))
        self.target = TripTarget(
            "北京南", "上海虹桥", "VNP", "AOH", "2099-01-20",
            seats=("二等座",), passengers=("张三",),
            sale_time="12:45", presale_days=15, max_retry=2,
        )
        self.sale_epoch = sale_start_datetime(self.target).timestamp()

    def tearDown(self):
        self.tmp.cleanup()

    def _runner(self, clock, policy):
        job = RunnerJob("测试账号", "cookie", self.target, MODE_SALE)
        runner = AccountRunner(
            job, policy, _Notifier(), self.journal, CommitGate(True),
            CriticalTracker(), _Stop(clock),
            session_factory=lambda cookie: _Session(), clock=clock,
        )
        runner._sale_epoch = self.sale_epoch
        runner._sale_start_logged = True
        runner._sale_end_logged = False
        return runner

    def _policy(self, post_seconds):
        return RuntimePolicy(
            poll_interval=4.0, jitter=0.0, sale_interval=3.0,
            sale_lead_seconds=20.0, sale_window_seconds=30.0,
            post_window_fast_seconds=post_seconds, post_window_interval=2.0,
        )

    def test_default_off_falls_back_to_poll_interval_after_window(self):
        clock = _Clock(self.sale_epoch + 35.0)
        runner = self._runner(clock, self._policy(0.0))
        self.assertAlmostEqual(runner._poll_period(), 4.0, places=6)

    def test_enabled_uses_post_window_interval_then_returns_to_poll_interval(self):
        clock = _Clock(self.sale_epoch + 35.0)
        runner = self._runner(clock, self._policy(300.0))
        # 缓速档间隔带 ±5% 抖动：2.0 秒档实际返回 1.9–2.1 秒
        self.assertGreaterEqual(runner._poll_period(), 1.9)
        self.assertLessEqual(runner._poll_period(), 2.1)
        exit_event = next(e for e in runner.timeline.events if e["event"] == "sprint_exit")
        self.assertEqual(exit_event["fields"]["post_window_fast_seconds"], 300.0)
        clock.current = self.sale_epoch + 30.0 + 300.0
        self.assertAlmostEqual(runner._poll_period(), 4.0, places=6)

    def test_risk_cooldown_during_post_window_uses_normal_interval(self):
        clock = _Clock(self.sale_epoch + 35.0)
        runner = self._runner(clock, self._policy(300.0))
        runner._risk_cooldown_until = time.monotonic() + 100.0
        self.assertAlmostEqual(runner._poll_period(), 4.0, places=6)


@unittest.skipUnless(_tk_available(), "Tk display not available")
class PostWindowPlanPreviewTest(unittest.TestCase):
    def test_plan_preview_shows_enabled_post_window_and_extra_queries(self):
        import app as app_module
        from server_clock import clear_last_clock_sync

        root = tk.Tk()
        root.geometry("1000x720+0+0")
        root.update()
        root.sale_cfg = {
            "sale_date": "2099-12-17", "sale_time": "12:15", "presale_days": 15,
            "sale_lead_seconds": 20, "sale_window_seconds": 30,
            "post_window_fast_seconds": 300, "post_window_interval": 2.0,
            "turbo_sale": False, "sale_interval": 3.0,
        }
        root.prefs = {"interval": "4"}
        root._last_turbo_interval = None
        root._last_experiment_tag = ""
        root._save_preferences = lambda: None
        target = TripTarget(
            "北京南", "上海虹桥", "VNP", "AOH", "2099-12-18",
            trains=("T3591",), seats=("二等座",), passengers=("张三",), sale_time="12:15",
        )
        clear_last_clock_sync()
        dialog = None
        try:
            dialog = app_module.SaleModeDialog(root, target)
            dialog.update_idletasks()
            text = dialog.plan_var.get()
            self.assertIn("已启用缓速档，预计额外 75 次查询", text)
            self.assertIn("冲刺结束后 300 秒内约每 2 秒查票", text)
            dialog.post_window_var.set("0")
            dialog._update_plan()
            self.assertIn("未启用（默认关闭）", dialog.plan_var.get())
        finally:
            clear_last_clock_sync()
            if dialog is not None:
                try:
                    dialog.destroy()
                except Exception:
                    pass
            root.destroy()


if __name__ == "__main__":
    unittest.main()
