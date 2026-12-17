# -*- coding: utf-8 -*-
"""就绪预热、时间线、发送时刻调度与下单链路预热测试（全离线）。"""
import logging
import os
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from domain import (
    MODE_BUY, MODE_SALE, OUTCOME_ORDERED, OUTCOME_RETRYABLE, OUTCOME_STOPPED,
    RunnerJob, RuntimePolicy, TripTarget, RouteOption,
)
from engine import AccountRunner, CommitGate, CriticalTracker, SALE_WARMUP_LEAD_SECONDS
from errors import AuthExpired, BusinessRejected, RateLimited, TransientNetworkError
from power_guard import ES_CONTINUOUS, ES_SYSTEM_REQUIRED, keep_system_awake
from query import RouteTicketCollector
from server_clock import ServerClock, sale_start_datetime
from settings import parse_runtime
from state import OrderJournal
from timeline import RunTimeline


class DummyNotifier:
    def __init__(self):
        self.messages = []

    def send(self, title, text):
        self.messages.append((title, text))
        return True


class SimpleSession:
    def bootstrap(self):
        pass

    def close(self):
        pass


class FakeClock:
    def __init__(self, current):
        self.current = float(current)
        self.offset = 0.0
        self.synced = False
        self.roundtrip = 0.0
        self.uncertainty = 0.0
        self.samples = ()
        self.sync_samples = []

    def now(self):
        return self.current

    def sync(self, sess, samples=1):
        self.synced = True
        self.sync_samples.append(samples)
        self.roundtrip = 0.05
        self.uncertainty = 0.525
        self.samples = tuple({"offset": 0.0, "rtt": 0.05} for _ in range(max(1, int(samples))))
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


class SaleWarmupTest(unittest.TestCase):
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

    def _runner(self, clock, *, mode=MODE_SALE, stop_event=None):
        job = RunnerJob("测试账号", "cookie", self.target, mode)
        return AccountRunner(
            job, self.policy, DummyNotifier(), self.journal, CommitGate(True),
            CriticalTracker(), stop_event or FakeStopEvent(clock),
            session_factory=lambda cookie: SimpleSession(), clock=clock,
        )

    def test_warmup_runs_before_standby_and_records_timeline_order(self):
        clock = FakeClock(self.sale_epoch - 200.0)
        runner = self._runner(clock)
        discover = MagicMock(return_value="https://example.invalid/otn/leftTicket/queryTest")
        baseline = MagicMock(return_value={"OLD"})
        contacts = MagicMock(return_value=["张三"])
        with patch.multiple(
            "engine", discover_query_path=discover, query_unfinished_ids=baseline,
        ), patch("login_qr.contact_names", contacts):
            self.assertIsNone(runner._prepare_sale(SimpleSession()))
        self.assertAlmostEqual(
            clock.current, self.sale_epoch - 20.0, places=5,
        )
        self.assertEqual(runner.timeline.anchor, self.sale_epoch)
        events = [e["event"] for e in runner.timeline.events]
        expected = [
            "sale_schedule", "clock_sync_start", "clock_sync_done", "warmup_start",
            "query_path_ready", "baseline_prefetched", "contacts_prechecked",
            "warmup_done", "ready", "standby_enter",
        ]
        self.assertEqual(events[:len(expected)], expected)
        self.assertEqual(clock.sync_samples, [3])
        self.assertEqual(runner._prefetched_baseline, frozenset({"OLD"}))
        self.assertEqual(runner._query_url, "https://example.invalid/otn/leftTicket/queryTest")
        sync_done = next(e for e in runner.timeline.events if e["event"] == "clock_sync_done")
        self.assertAlmostEqual(sync_done["fields"]["uncertainty"], 0.525)
        ready = next(e for e in runner.timeline.events if e["event"] == "ready")
        self.assertTrue(ready["fields"]["query_path"])
        self.assertTrue(ready["fields"]["baseline_prefetched"])
        self.assertEqual(ready["fields"]["passengers"]["matched"], 1)
        # 预热和校时都在开售前、且早于正式待命查票时间。
        warmup = next(e for e in runner.timeline.events if e["event"] == "warmup_start")
        self.assertAlmostEqual(warmup["sale_offset"], -(20.0 + SALE_WARMUP_LEAD_SECONDS), places=5)
        self.assertEqual(clock.current, self.sale_epoch - self.policy.sale_lead_seconds)

    def test_warmup_failures_are_non_blocking_warnings(self):
        clock = FakeClock(self.sale_epoch - 200.0)
        runner = self._runner(clock)
        with patch.multiple(
            "engine",
            discover_query_path=MagicMock(side_effect=TransientNetworkError("net down")),
            query_unfinished_ids=MagicMock(side_effect=RateLimited("limited")),
        ), patch("login_qr.contact_names", MagicMock(side_effect=BusinessRejected("denied"))):
            outcome = runner._prepare_sale(SimpleSession())
        self.assertIsNone(outcome)
        self.assertTrue(runner._warmup_done)
        self.assertIsNone(runner._query_url)
        self.assertIsNone(runner._prefetched_baseline)
        self.assertEqual(runner._passenger_precheck, {"error": "BusinessRejected"})
        events = {e["event"]: e for e in runner.timeline.events}
        for name in ("query_path_warning", "baseline_prefetch_failed", "contacts_precheck_failed"):
            self.assertIn(name, events)
            self.assertEqual(events[name]["level"], logging.WARNING)
        ready = events["ready"]["fields"]
        self.assertFalse(ready["query_path"])
        self.assertFalse(ready["baseline_prefetched"])

    def test_auth_expiry_during_warmup_propagates(self):
        clock = FakeClock(self.sale_epoch - 200.0)
        runner = self._runner(clock)
        with patch.multiple(
            "engine",
            discover_query_path=MagicMock(side_effect=AuthExpired("expired")),
            query_unfinished_ids=MagicMock(return_value=set()),
        ), patch("login_qr.contact_names", MagicMock(return_value=[])):
            with self.assertRaises(AuthExpired):
                runner._prepare_sale(SimpleSession())

    def test_started_inside_window_skips_long_wait_and_uses_one_clock_sample(self):
        clock = FakeClock(self.sale_epoch + 5.0)
        runner = self._runner(clock)
        with patch.multiple(
            "engine",
            discover_query_path=MagicMock(return_value="https://example.invalid/queryA"),
            query_unfinished_ids=MagicMock(return_value=set()),
        ), patch("login_qr.contact_names", MagicMock(return_value=["张三"])):
            self.assertIsNone(runner._prepare_sale(SimpleSession()))
        self.assertEqual(clock.sync_samples, [1])
        events = {e["event"]: e for e in runner.timeline.events}
        self.assertTrue(events["ready"]["fields"]["late_start"])
        self.assertTrue(runner._sale_start_logged)

    def test_large_background_interval_extends_warmup_but_ends_before_standby(self):
        clock = FakeClock(self.sale_epoch - 500.0)
        runner = self._runner(clock)
        session = SimpleSession()
        session.background_interval = 18.0
        with patch.multiple(
            "engine",
            discover_query_path=MagicMock(return_value="https://example.invalid/queryA"),
            query_unfinished_ids=MagicMock(return_value=set()),
        ), patch("login_qr.contact_names", MagicMock(return_value=["张三"])):
            self.assertIsNone(runner._prepare_sale(session))
        warmup = next(e for e in runner.timeline.events if e["event"] == "warmup_start")
        self.assertAlmostEqual(
            warmup["sale_offset"], -(self.policy.sale_lead_seconds + max(30.0, 5.0 + 4.0 * 18.0)),
            places=4,
        )
        self.assertEqual(clock.sync_samples, [3])
        self.assertAlmostEqual(clock.current, self.sale_epoch - self.policy.sale_lead_seconds, places=4)


class TimelineAndPowerTest(unittest.TestCase):
    def test_timeline_records_sale_offset_and_logs_single_line(self):
        logs = []
        state = {"mono": 10.0}
        timeline = RunTimeline(
            lambda level, message: logs.append((level, message)),
            now_fn=lambda: 105.25, monotonic=lambda: state["mono"], anchor=100.0,
        )
        record = timeline.mark("probe", level=logging.INFO, attempt=3, ok=True)
        self.assertAlmostEqual(record["elapsed"], 0.0)
        self.assertAlmostEqual(record["sale_offset"], 5.25)
        self.assertEqual(logs[0][0], logging.INFO)
        self.assertIn("[时间线] event=probe", logs[0][1])
        self.assertIn("sale_offset=+5.250s", logs[0][1])
        self.assertIn("attempt=3", logs[0][1])
        self.assertIn("ok=true", logs[0][1])
        state["mono"] = 12.5
        timeline.mark("done")
        self.assertAlmostEqual(timeline.events[-1]["elapsed"], 2.5)

    @patch("power_guard._set_thread_execution_state", return_value=True)
    def test_awake_guard_sets_and_clears_continuous_request(self, setter):
        with keep_system_awake(True) as active:
            self.assertTrue(active)
        self.assertEqual(setter.call_args_list[0].args[0], ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
        self.assertEqual(setter.call_args_list[1].args[0], ES_CONTINUOUS)

    @patch("power_guard._set_thread_execution_state")
    def test_awake_guard_disabled_makes_no_system_call(self, setter):
        with keep_system_awake(False) as active:
            self.assertFalse(active)
        setter.assert_not_called()


class ServerClockSamplesTest(unittest.TestCase):
    def test_multi_sample_uses_lowest_rtt_and_reports_uncertainty(self):
        stamps = iter([100.0, 101.0, 102.0, 102.2, 110.0, 110.4])
        responses = [
            SimpleNamespace(status_code=200, headers={"Date": "Tue, 15 Dec 2026 10:00:00 GMT"}),
            SimpleNamespace(status_code=200, headers={"Date": "Tue, 15 Dec 2026 10:00:02 GMT"}),
            SimpleNamespace(status_code=200, headers={"Date": "Tue, 15 Dec 2026 10:00:11 GMT"}),
        ]
        sess = SimpleNamespace(get=MagicMock(side_effect=responses))
        clock = ServerClock(now_fn=lambda: next(stamps))
        offset = clock.sync(sess, samples=3)
        date_two = 1797328802.0  # 2026-12-15 10:00:02 UTC
        self.assertAlmostEqual(offset, date_two + 0.5 - 102.1)
        self.assertAlmostEqual(clock.roundtrip, 0.2)
        self.assertAlmostEqual(clock.uncertainty, 0.6)
        self.assertEqual(len(clock.samples), 3)
        self.assertEqual(sess.get.call_count, 3)

    def test_partial_clock_sync_failure_keeps_earlier_samples(self):
        stamps = iter([100.0, 100.4, 110.0])
        good = SimpleNamespace(status_code=200, headers={"Date": "Tue, 15 Dec 2026 10:00:00 GMT"})
        sess = SimpleNamespace(get=MagicMock(side_effect=[good, RuntimeError("timeout")]))
        clock = ServerClock(now_fn=lambda: next(stamps))
        offset = clock.sync(sess, samples=3)
        self.assertTrue(clock.synced)
        self.assertEqual(len(clock.samples), 1)
        self.assertAlmostEqual(clock.roundtrip, 0.4)
        self.assertAlmostEqual(offset, 1797328800.0 + 0.5 - 100.2)


class SchedulerTest(unittest.TestCase):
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

    def _runner(self, clock, mode=MODE_SALE):
        job = RunnerJob("测试账号", "cookie", self.target, mode)
        return AccountRunner(
            job, RuntimePolicy(poll_interval=4.0, jitter=0.0, sale_interval=3.0),
            DummyNotifier(), self.journal, CommitGate(True), CriticalTracker(),
            FakeStopEvent(clock), session_factory=lambda cookie: SimpleSession(), clock=clock,
        )

    def test_schedule_wait_subtracts_response_time_from_period(self):
        clock = FakeClock(self.sale_epoch - 30.0)
        runner = self._runner(clock)
        with patch("engine.time.monotonic", return_value=102.0):
            wait, elapsed, aligned = runner._schedule_wait(100.0, 100.2, 3.0)
        self.assertAlmostEqual(elapsed, 1.8)
        self.assertAlmostEqual(wait, 1.2)
        self.assertFalse(aligned)

    def test_schedule_wait_falls_back_to_round_start_when_send_time_unknown(self):
        clock = FakeClock(self.sale_epoch - 30.0)
        runner = self._runner(clock)
        with patch("engine.time.monotonic", return_value=102.0):
            wait, elapsed, aligned = runner._schedule_wait(100.0, None, 3.0)
        self.assertAlmostEqual(elapsed, 2.0)
        self.assertAlmostEqual(wait, 1.0)
        self.assertFalse(aligned)

    def test_schedule_wait_aligns_last_pre_sale_send_to_boundary(self):
        clock = FakeClock(self.sale_epoch - 0.4)
        runner = self._runner(clock)
        runner._sale_epoch = self.sale_epoch
        with patch("engine.time.monotonic", return_value=100.5):
            wait, elapsed, aligned = runner._schedule_wait(100.0, 100.0, 3.0)
        self.assertAlmostEqual(elapsed, 0.5)
        self.assertAlmostEqual(wait, 0.4, places=5)
        self.assertTrue(aligned)

    def test_schedule_wait_keeps_earlier_regular_slot_when_before_sale(self):
        clock = FakeClock(self.sale_epoch - 5.0)
        runner = self._runner(clock)
        runner._sale_epoch = self.sale_epoch
        with patch("engine.time.monotonic", return_value=100.5):
            wait, _elapsed, aligned = runner._schedule_wait(100.0, 100.0, 3.0)
        self.assertAlmostEqual(wait, 2.5)
        self.assertFalse(aligned)

    def test_default_transaction_gap_is_reduced_but_above_floor(self):
        self.assertEqual(RuntimePolicy().transaction_gap, 0.3)
        self.assertGreaterEqual(RuntimePolicy().transaction_gap, 0.1)
        policy, _notify = parse_runtime({})
        self.assertEqual(policy.transaction_gap, 0.3)
        policy, _notify = parse_runtime({"transaction_gap": 0.5})
        self.assertEqual(policy.transaction_gap, 0.5)


class EngineWatchDedupeTest(unittest.TestCase):
    def test_watch_mode_skips_backup_station_request_already_covered(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        journal = OrderJournal(os.path.join(tmp.name, "orders.db"))
        target = TripTarget(
            "长沙", "邵阳", "CSQ", "SYQ", "2099-01-02",
            from_options=(("长沙", "CSQ"), ("长沙南", "CWQ")),
            to_options=(("邵阳", "SYQ"),),
            seats=("二等座",), passengers=("张三",), max_retry=1,
        )
        job = RunnerJob("测试账号", "cookie", target, "watch")
        notifier = DummyNotifier()
        runner = AccountRunner(
            job, RuntimePolicy(poll_interval=0.001, jitter=0.0),
            notifier, journal, CommitGate(True), CriticalTracker(), threading.Event(),
            session_factory=lambda cookie: SimpleSession(),
        )
        ticket = {
            "train_no": "5l000G2", "train_code": "G2", "from_code": "CWQ",
            "to_code": "SYQ", "start_time": "07:00", "arrive_time": "09:00",
            "duration": "02:00", "can_buy": "Y", "secret_str": "x",
            "seats": {"二等座": 5}, "seat_status": {"二等座": "5"},
        }
        query_mock = MagicMock(return_value=([ticket], ""))
        with patch.multiple(
            "engine",
            discover_query_path=MagicMock(return_value="https://example.invalid/query"),
            query=query_mock,
        ):
            outcome = runner._poll_loop(SimpleSession())
        self.assertEqual(outcome.kind, "exhausted")
        self.assertEqual(query_mock.call_count, 1)
        self.assertEqual(notifier.messages[0][0], "12306 有余票")
        events = {e["event"]: e for e in runner.timeline.events}
        self.assertIn("route_dedupe", events)
        self.assertEqual(events["route_dedupe"]["fields"]["skipped"], ["长沙南→邵阳"])
        self.assertEqual(events["route_dedupe"]["fields"]["queried"], ["长沙→邵阳"])


class RouteCollectorTest(unittest.TestCase):
    def setUp(self):
        self.routes = [
            RouteOption("长沙", "邵阳", "CSQ", "SYQ"),
            RouteOption("长沙南", "邵阳", "CWQ", "SYQ"),
        ]

    @staticmethod
    def _ticket(secret):
        return {
            "train_no": "5l000T6247", "train_code": "T6247",
            "from_code": "CWQ", "to_code": "SYQ",
            "start_time": "06:55", "arrive_time": "08:13", "duration": "01:18",
            "secret_str": secret, "seats": {"二等座": 5},
        }

    def test_readonly_collector_skips_backup_request_covered_by_first_response(self):
        collector = RouteTicketCollector(self.routes)
        first = self._ticket("secret-from-primary")
        collector.add(self.routes[0], [first])
        self.assertEqual(collector.pending_routes(), [])
        self.assertEqual([o.label for o in collector.skipped_routes()], ["长沙南→邵阳"])
        self.assertEqual([(t["train_code"], t["secret_str"]) for t in collector.tickets()],
                         [("T6247", "secret-from-primary")])
        self.assertEqual(len(collector.queried_routes), 1)

    def test_purchase_collector_keeps_backup_request_and_prefers_matching_secret(self):
        collector = RouteTicketCollector(self.routes, dedupe_queries=False)
        primary_copy = self._ticket("secret-from-primary")
        exact_copy = self._ticket("secret-from-backup")
        collector.add(self.routes[0], [primary_copy])
        self.assertEqual([o.label for o in collector.pending_routes()], ["长沙南→邵阳"])
        self.assertEqual(collector.skipped_routes(), [])
        collector.add(self.routes[1], [exact_copy])
        self.assertEqual(collector.pending_routes(), [])
        self.assertEqual(collector.tickets()[0]["secret_str"], "secret-from-backup")
        self.assertEqual(collector.duplicate_rows, 1)
        self.assertEqual(len(collector.seen_rows), 1)

    def test_non_whitelisted_station_rows_are_still_dropped_and_counted(self):
        collector = RouteTicketCollector(self.routes)
        rogue = self._ticket("rogue")
        rogue["to_code"] = "OVQ"
        collector.add(self.routes[0], [rogue])
        self.assertEqual(collector.tickets(), [])
        self.assertEqual(collector.ignored_count, 1)
        # 非法行不能作为“已覆盖”别的白名单组合的依据。
        self.assertEqual([o.label for o in collector.pending_routes()], ["长沙南→邵阳"])


class OrderPrefetchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.journal = OrderJournal(os.path.join(self.tmp.name, "orders.db"))
        self.target = TripTarget(
            "北京南", "上海虹桥", "VNP", "AOH", "2099-01-20",
            trains=("G1",), seats=("二等座",), passengers=("张三",),
            ticket_type="1", max_retry=2,
        )

    def tearDown(self):
        self.tmp.cleanup()

    def _runner(self):
        job = RunnerJob("测试账号", "cookie", self.target, MODE_BUY)
        return AccountRunner(
            job, RuntimePolicy(poll_interval=3.0, order_wait_timeout=1.0, transaction_gap=0.3),
            DummyNotifier(), self.journal, CommitGate(True), CriticalTracker(),
            threading.Event(), session_factory=lambda cookie: SimpleSession(),
        )

    @staticmethod
    def _patches(**overrides):
        values = {
            "query_unfinished_ids": MagicMock(return_value={"LIVE"}),
            "submit_request": MagicMock(return_value={"status": True}),
            "init_dc": MagicMock(return_value={
                "token": "TOKEN", "key_check_isChange": "K",
                "leftTicketStr": "L", "train_location": "H", "ypInfoDetail": "Y",
            }),
            "list_passengers": MagicMock(return_value=[{"passenger_name": "张三"}]),
            "match_passengers": MagicMock(return_value=[{"passenger_name": "张三"}]),
            "build_passenger_strings": MagicMock(return_value=("ticket", "old")),
            "check_order": MagicMock(return_value={"isCheckOrderInfo": "Y"}),
            "queue_count": MagicMock(return_value={"countT": "0"}),
            "confirm": MagicMock(return_value=True),
            "wait_order": MagicMock(return_value="E900"),
        }
        values.update(overrides)
        return values

    def test_first_order_reuses_prefetched_baseline_without_live_request(self):
        runner = self._runner()
        runner._prefetched_baseline = frozenset({"OLD"})
        patches = self._patches()
        with patch.multiple("engine", **patches):
            outcome = runner._execute_order(SimpleSession(), {"train_code": "G1"}, "二等座")
        self.assertEqual(outcome.kind, OUTCOME_ORDERED)
        patches["query_unfinished_ids"].assert_not_called()
        self.assertEqual(self.journal.get(outcome.run_id).baseline_ids, ("OLD",))
        self.assertIsNone(runner._prefetched_baseline)
        baseline_event = next(e for e in runner.timeline.events if e["event"] == "order_baseline")
        self.assertEqual(baseline_event["fields"]["source"], "warmup_prefetch")
        self.assertTrue(any(e["event"] == "order_confirm_ack" for e in runner.timeline.events))
        order_events = [e["event"] for e in runner.timeline.events if e["event"].startswith("order_")]
        for name in ("order_start", "order_submit", "order_init", "order_passengers", "order_check", "order_queue"):
            self.assertIn(name, order_events)

    def test_retry_after_prefetch_consumed_fetches_live_baseline(self):
        runner = self._runner()
        runner._prefetched_baseline = frozenset({"OLD"})
        patches = self._patches(
            submit_request=MagicMock(side_effect=[
                BusinessRejected("submit failed", step="submit"), {"status": True},
            ]),
        )
        with patch.multiple("engine", **patches):
            first = runner._execute_order(SimpleSession(), {"train_code": "G1"}, "二等座")
            self.assertEqual(first.kind, OUTCOME_RETRYABLE)
            self.assertIsNone(runner._prefetched_baseline)
            patches["query_unfinished_ids"].assert_not_called()
            second = runner._execute_order(SimpleSession(), {"train_code": "G1"}, "二等座")
        self.assertEqual(second.kind, OUTCOME_ORDERED)
        self.assertEqual(patches["query_unfinished_ids"].call_count, 1)
        self.assertEqual(self.journal.get(first.run_id).baseline_ids, ("OLD",))
        self.assertEqual(self.journal.get(second.run_id).baseline_ids, ("LIVE",))
        source_events = [e for e in runner.timeline.events if e["event"] == "order_baseline"]
        self.assertEqual([e["fields"]["source"] for e in source_events], ["warmup_prefetch", "live"])


if __name__ == "__main__":
    unittest.main()
