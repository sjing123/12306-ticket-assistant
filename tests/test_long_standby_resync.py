# -*- coding: utf-8 -*-
"""长时间待命二次粗校时（路线 P1-3）：只在长待命发生、wake_at 前完成、不挤占待命首轮。"""
from __future__ import annotations

import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from domain import MODE_SALE, RunnerJob, RuntimePolicy, TripTarget
from engine import AccountRunner, CommitGate, CriticalTracker
from server_clock import sale_start_datetime
from state import OrderJournal


class DummyNotifier:
    def send(self, title, text):
        return True


class SimpleSession:
    background_interval = 0.0

    def close(self):
        pass


class RecordingClock:
    def __init__(self, current):
        self.current = current
        self.offset = 0.0
        self.synced = False
        self.precise = False
        self.roundtrip = 0.0
        self.uncertainty = 0.0
        self.samples = ()
        self.sync_calls = []

    def now(self):
        return self.current

    def sync(self, sess, samples=1):
        self.sync_calls.append(samples)
        self.synced = True
        self.roundtrip = 0.02
        self.uncertainty = 0.51
        self.samples = tuple({} for _ in range(max(1, int(samples))))
        return self.offset

    def advance(self, seconds):
        self.current += seconds


class AdvancingStopEvent:
    def __init__(self, clock):
        self.clock = clock
        self.stopped = False

    def is_set(self):
        return self.stopped

    def wait(self, timeout):
        self.clock.advance(timeout)
        return False


class LongStandbyResyncTest(unittest.TestCase):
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

    def _prepare(self, clock, policy):
        job = RunnerJob("测试账号", "cookie", self.target, MODE_SALE)
        runner = AccountRunner(
            job, policy, DummyNotifier(), self.journal, CommitGate(True),
            CriticalTracker(), AdvancingStopEvent(clock),
            session_factory=lambda cookie: SimpleSession(), clock=clock,
        )
        with patch.multiple(
            "engine",
            discover_query_path=MagicMock(return_value="https://example.invalid/query"),
            query_unfinished_ids=MagicMock(return_value=set()),
        ), patch("login_qr.contact_names", MagicMock(return_value=["张三"])):
            outcome = runner._prepare_sale(SimpleSession())
        return runner, outcome

    def _policy(self, lead):
        return RuntimePolicy(
            poll_interval=4.0, jitter=0.0, sale_interval=3.0,
            sale_lead_seconds=float(lead), sale_window_seconds=30.0,
        )

    def test_long_standby_does_single_sample_resync_before_wake(self):
        clock = RecordingClock(self.sale_epoch - 1000.0)
        runner, outcome = self._prepare(clock, self._policy(600.0))
        self.assertIsNone(outcome)
        self.assertEqual(clock.sync_calls, [3, 1])
        events = {e["event"]: e for e in runner.timeline.events}
        self.assertIn("clock_resync_done", events)
        self.assertAlmostEqual(events["clock_resync_done"]["sale_offset"], -603.0, places=1)
        # 不挤占待命首轮：最终停在 wake_at（开售前 600 秒）等待查票
        self.assertAlmostEqual(clock.now(), self.sale_epoch - 600.0, places=3)

    def test_short_standby_does_not_resync(self):
        clock = RecordingClock(self.sale_epoch - 1000.0)
        runner, outcome = self._prepare(clock, self._policy(20.0))
        self.assertIsNone(outcome)
        self.assertEqual(clock.sync_calls, [3])
        self.assertNotIn("clock_resync_done", [e["event"] for e in runner.timeline.events])

    def test_precise_clock_is_not_overwritten_by_second_coarse_sync(self):
        clock = RecordingClock(self.sale_epoch - 1000.0)
        clock.precise = True
        runner, outcome = self._prepare(clock, self._policy(600.0))
        self.assertIsNone(outcome)
        self.assertEqual(clock.sync_calls, [3])
        self.assertNotIn("clock_resync_done", [e["event"] for e in runner.timeline.events])


if __name__ == "__main__":
    unittest.main()
