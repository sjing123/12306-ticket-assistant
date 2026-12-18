# -*- coding: utf-8 -*-
import os
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from domain import (
    MODE_SALE, OUTCOME_STOPPED, RunnerJob, RuntimePolicy, TripTarget,
)
from engine import AccountRunner, CommitGate, CriticalTracker
from server_clock import (
    CST, ServerClock, format_china_time, parse_china_datetime,
    sale_start_datetime,
)
from state import OrderJournal


class DummyNotifier:
    def __init__(self):
        self.messages = []

    def send(self, title, text):
        self.messages.append((title, text))
        return True


class SimpleSession:
    def __init__(self):
        self.closed = False

    def bootstrap(self):
        pass

    def close(self):
        self.closed = True


class FakeClock:
    def __init__(self, current):
        self.current = current
        self.offset = 0.0
        self.synced = False
        self.roundtrip = 0.0

    def now(self):
        return self.current

    def sync(self, sess, samples=1):
        self.synced = True
        self.sync_samples = samples
        self.roundtrip = 0.02
        self.uncertainty = 0.51
        self.samples = tuple({} for _ in range(max(1, int(samples))))
        return 0.0

    def advance(self, seconds):
        self.current += seconds


class FakeStopEvent:
    def __init__(self, clock, stop_on_wait=False):
        self.clock = clock
        self.stop_on_wait = stop_on_wait
        self.stopped = False

    def is_set(self):
        return self.stopped

    def wait(self, timeout):
        if self.stop_on_wait:
            self.stopped = True
            return True
        self.clock.advance(timeout)
        return False


class SaleTimeTest(unittest.TestCase):
    def test_auto_presale_date_and_explicit_date(self):
        target = TripTarget(
            "北京南", "上海虹桥", "VNP", "AOH", "2026-12-20",
            sale_time="12:45", presale_days=15,
        )
        sale_dt = sale_start_datetime(target)
        # 预售期 15 天按“含当天”口径：12-06 到 12-20 含首尾共 15 天。
        self.assertEqual(sale_dt.strftime("%Y-%m-%d %H:%M"), "2026-12-06 12:45")
        self.assertEqual(sale_dt.utcoffset(), timedelta(hours=8))
        explicit = TripTarget(
            "北京南", "上海虹桥", "VNP", "AOH", "2026-12-20",
            sale_date="2026-12-06", sale_time="08:00",
        )
        self.assertEqual(
            sale_start_datetime(explicit).strftime("%Y-%m-%d %H:%M"),
            "2026-12-06 08:00",
        )

    def test_parse_china_datetime_accepts_seconds(self):
        value = parse_china_datetime("2026-12-20", "07:00:05")
        self.assertEqual(value.tzinfo, CST)
        self.assertEqual((value.hour, value.minute, value.second), (7, 0, 5))
        with self.assertRaises(ValueError):
            parse_china_datetime("2026-13-40", "07:00")
        with self.assertRaises(ValueError):
            sale_start_datetime(TripTarget("a", "b", "A", "B", "2026-12-20"))

    def test_server_clock_uses_date_header_midpoint(self):
        date_epoch = datetime(2026, 12, 15, 10, 0, 0, tzinfo=timezone.utc).timestamp()
        samples = iter([100.0, 101.0])
        clock = ServerClock(now_fn=lambda: next(samples))
        sess = SimpleNamespace(get=lambda url, priority=None: SimpleNamespace(
            status_code=200,
            headers={"Date": "Tue, 15 Dec 2026 10:00:00 GMT"},
        ))
        offset = clock.sync(sess)
        self.assertTrue(clock.synced)
        self.assertAlmostEqual(clock.roundtrip, 1.0)
        # HTTP Date 只有整秒精度：以 [Date, Date+1) 的中点估计服务器时刻。
        self.assertAlmostEqual(offset, date_epoch + 0.5 - 100.5)
        self.assertAlmostEqual(clock.uncertainty, 0.5 + 0.5)
        self.assertEqual(len(clock.samples), 1)


class SaleTimingEngineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.journal = OrderJournal(os.path.join(self.tmp.name, "orders.db"))
        self.target = TripTarget(
            "北京南", "上海虹桥", "VNP", "AOH", "2099-01-20",
            seats=("二等座",), passengers=("张三",),
            sale_time="12:45", presale_days=15, max_retry=2,
        )
        self.sale_epoch = sale_start_datetime(self.target).timestamp()
        self.policy = RuntimePolicy(
            poll_interval=4.0, jitter=0.0, sale_interval=3.0,
            sale_lead_seconds=20.0, sale_window_seconds=180.0,
        )

    def tearDown(self):
        self.tmp.cleanup()

    def _runner(self, clock):
        job = RunnerJob("测试账号", "cookie", self.target, MODE_SALE)
        event = FakeStopEvent(clock)
        return AccountRunner(
            job, self.policy, DummyNotifier(), self.journal,
            CommitGate(True), CriticalTracker(), event,
            session_factory=lambda cookie: SimpleSession(), clock=clock,
        )

    def test_prepare_sale_waits_until_lead_then_syncs(self):
        clock = FakeClock(self.sale_epoch - 1000.0)
        runner = self._runner(clock)
        discover = MagicMock(return_value="https://example.invalid/leftTicket/queryTest")
        baseline = MagicMock(return_value={"OLD"})
        contacts = MagicMock(return_value=["张三"])
        with patch.multiple(
            "engine", discover_query_path=discover, query_unfinished_ids=baseline,
        ), patch("login_qr.contact_names", contacts):
            self.assertIsNone(runner._prepare_sale(SimpleSession()))
        self.assertTrue(clock.synced)
        self.assertEqual(clock.sync_samples, 3)
        self.assertAlmostEqual(clock.now(), self.sale_epoch - 20.0, places=5)
        self.assertEqual(runner._sale_epoch, self.sale_epoch)
        self.assertEqual(runner._query_url, "https://example.invalid/leftTicket/queryTest")
        self.assertEqual(runner._prefetched_baseline, frozenset({"OLD"}))
        self.assertTrue(runner._warmup_done)
        self.assertEqual(contacts.call_count, 1)
        self.assertEqual(
            runner._passenger_precheck,
            {"contacts": 1, "requested": 1, "matched": 1, "unmatched": 0},
        )

    def test_stop_during_sale_wait_returns_stopped(self):
        clock = FakeClock(self.sale_epoch - 1000.0)
        runner = self._runner(clock)
        runner.stop_event = FakeStopEvent(clock, stop_on_wait=True)
        with patch.multiple(
            "engine",
            discover_query_path=MagicMock(return_value="https://example.invalid/query"),
            query_unfinished_ids=MagicMock(return_value=set()),
        ), patch("login_qr.contact_names", MagicMock(return_value=[])):
            outcome = runner._prepare_sale(SimpleSession())
        self.assertEqual(outcome.kind, OUTCOME_STOPPED)

    def test_sale_delay_aligns_boundary_then_uses_minimum_three_seconds(self):
        clock = FakeClock(self.sale_epoch - 1.0)
        runner = self._runner(clock)
        runner._sale_epoch = self.sale_epoch
        runner._sale_start_logged = False
        runner._sale_end_logged = False
        self.assertAlmostEqual(runner._poll_delay(), 1.0)

        clock.current = self.sale_epoch + 0.1
        delay = runner._poll_delay()
        self.assertGreaterEqual(delay, 3.0)
        self.assertLessEqual(delay, 3.16)
        self.assertTrue(runner._sale_start_logged)
        self.assertFalse(runner._sale_end_logged)

        clock.current = self.sale_epoch + 181.0
        self.assertEqual(runner._poll_delay(), 4.0)
        self.assertTrue(runner._sale_end_logged)


if __name__ == "__main__":
    unittest.main()
