# -*- coding: utf-8 -*-
"""极速开售（无限制模式）离线回归：配置、偏好迁移、会话节奏、冷却与下单间隔。"""
import json
import os
import tempfile
import time
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from app import default_preferences, load_ui_preferences, save_ui_preferences
from domain import (
    MODE_BUY, MODE_OBSERVE, MODE_SALE, OUTCOME_EXHAUSTED, OUTCOME_ORDERED, RouteOption,
    RunOutcome, RunnerJob, RuntimePolicy, STANDARD_SALE_MIN_INTERVAL,
    TURBO_SALE_DEFAULT_INTERVAL, TURBO_SALE_DEFAULT_TRANSACTION_GAP,
    TURBO_SALE_MIN_INTERVAL, TripTarget,
)
from engine import (
    AccountRunner, CommitGate, CriticalTracker, TURBO_BACKUP_EVERY,
    TURBO_BACKGROUND_FACTOR, TURBO_BURST_AFTER, TURBO_BURST_BEFORE,
    TURBO_BURST_CONNECTIONS, TURBO_BURST_PREWARM_LEAD, TURBO_BURST_SESSION_GAP,
    TURBO_BURST_STAGGER, TURBO_MIN_REQUEST_GAP, TURBO_RISK_HOLD_SECONDS,
    TURBO_RISK_MIN_PERIOD, TURBO_WAIT_POLL_INTERVAL,
)
from errors import ConfigError, RateLimited
from order import wait_order
from server_clock import ServerClock, estimate_date_edge_offset, sale_start_epoch
from session import RailSession
from settings import parse_runtime
from state import OrderJournal
from tests.helpers import make_response, make_ticket_field_row


class DummyNotifier:
    def send(self, title, text):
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

    def now(self):
        return self.current

    def sync(self, sess, samples=1):
        self.synced = True
        return 0.0


class RecordingStopEvent:
    """用等待时长推进假时钟，同时记录每次等待；不真正 sleep。"""

    def __init__(self, clock):
        self.clock = clock
        self.waits = []
        self.stopped = False

    def is_set(self):
        return self.stopped

    def set(self):
        self.stopped = True

    def wait(self, timeout):
        self.waits.append(float(timeout))
        self.clock.current += float(timeout)
        return False


class TurboSettingsTest(unittest.TestCase):
    def test_cli_runtime_defaults_to_standard_sale(self):
        policy, _notify = parse_runtime({})
        self.assertFalse(policy.turbo_sale)
        self.assertEqual(policy.sale_interval, STANDARD_SALE_MIN_INTERVAL)
        self.assertEqual(policy.sale_window_seconds, 30.0)
        self.assertEqual(policy.turbo_transaction_gap, TURBO_SALE_DEFAULT_TRANSACTION_GAP)
        self.assertEqual(policy.turbo_transaction_gap, 0.05)
        self.assertEqual(policy.transaction_gap, 0.3)
        self.assertEqual(policy.poll_interval, 4.0)

    def test_turbo_interval_and_transaction_gap_bounds(self):
        policy, _ = parse_runtime({
            "turbo_sale": True,
            "sale_interval": TURBO_SALE_MIN_INTERVAL,
            "turbo_transaction_gap": 0.03,
        })
        self.assertEqual(policy.sale_interval, 0.1)
        self.assertEqual(policy.turbo_transaction_gap, 0.03)
        policy, _ = parse_runtime({"turbo_sale": True, "sale_interval": 1.25})
        self.assertEqual(policy.sale_interval, 1.25)
        for bad in (0.09, 0, -1, 30.01, True, "0.3"):
            with self.assertRaises(ConfigError):
                parse_runtime({"turbo_sale": True, "sale_interval": bad})
        for bad in (0.02, 0.31, True, "0.08"):
            with self.assertRaises(ConfigError):
                parse_runtime({"turbo_sale": True, "turbo_transaction_gap": bad})
        with self.assertRaises(ConfigError):
            parse_runtime({"turbo_sale": "yes"})

    def test_explicit_legacy_mode_keeps_three_second_floor(self):
        policy, _ = parse_runtime({"turbo_sale": False})
        self.assertFalse(policy.turbo_sale)
        self.assertEqual(policy.sale_interval, STANDARD_SALE_MIN_INTERVAL)
        policy, _ = parse_runtime({"turbo_sale": False, "sale_interval": 3.5})
        self.assertEqual(policy.sale_interval, 3.5)
        with self.assertRaises(ConfigError):
            parse_runtime({"turbo_sale": False, "sale_interval": 0.3})
        with self.assertRaises(ConfigError):
            parse_runtime({"turbo_sale": False, "sale_interval": 2.9})

    def test_dataclass_default_stays_conservative_for_direct_callers(self):
        policy = RuntimePolicy()
        self.assertFalse(policy.turbo_sale)
        self.assertEqual(policy.sale_interval, 3.0)
        self.assertEqual(policy.sale_window_seconds, 30.0)
        self.assertEqual(policy.transaction_gap, 0.3)


class ClockThrottleBiasTest(unittest.TestCase):
    def test_clock_sample_excludes_local_throttle_wait(self):
        # get() 调用前 t0=90.0；本地节流等待 0.8 秒后真正发包；t1=91.0。
        stamps = iter([90.0, 91.0])
        session = SimpleNamespace(
            last_send_wall=90.8,
            get=lambda url, priority=None: SimpleNamespace(
                status_code=200,
                headers={"Date": "Tue, 15 Dec 2026 10:00:00 GMT"},
            ),
        )
        clock = ServerClock(now_fn=lambda: next(stamps))
        date_epoch = datetime(2026, 12, 15, 10, 0, 0, tzinfo=timezone.utc).timestamp()
        offset = clock.sync(session, samples=1)
        # 只把 90.8→91.0 的 0.2 秒当作往返，而不是把 0.8 秒节流等待也算进去。
        self.assertAlmostEqual(clock.roundtrip, 0.2)
        self.assertAlmostEqual(offset, date_epoch + 0.5 - 90.9)

    def test_clock_sample_falls_back_when_send_mark_is_unavailable(self):
        stamps = iter([100.0, 101.0])
        session = SimpleNamespace(get=lambda url, priority=None: SimpleNamespace(
            status_code=200,
            headers={"Date": "Tue, 15 Dec 2026 10:00:00 GMT"},
        ))
        clock = ServerClock(now_fn=lambda: next(stamps))
        date_epoch = datetime(2026, 12, 15, 10, 0, 0, tzinfo=timezone.utc).timestamp()
        self.assertAlmostEqual(clock.sync(session, samples=1), date_epoch + 0.5 - 100.5)


class TurboPreferencesTest(unittest.TestCase):
    def _load(self, data):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "ui_preferences.json")
            save_ui_preferences(data, path)
            return load_ui_preferences(path)

    def test_defaults_disable_turbo_sale_with_standard_interval_and_30s_window(self):
        prefs = default_preferences()
        self.assertFalse(prefs["turbo_sale"])
        self.assertEqual(prefs["sale_interval"], STANDARD_SALE_MIN_INTERVAL)
        self.assertEqual(prefs["sale_window_seconds"], 30)

    def test_legacy_preferences_migrate_to_standard_default(self):
        prefs = self._load({
            "sale_interval": 3.0, "sale_lead_seconds": 20,
            "sale_time": "12:45",
        })
        self.assertFalse(prefs["turbo_sale"])
        self.assertEqual(prefs["sale_interval"], STANDARD_SALE_MIN_INTERVAL)
        self.assertEqual(prefs["sale_window_seconds"], 30.0)
        self.assertEqual(prefs["sale_time"], "12:45")

    def test_unversioned_old_prefs_file_migrates_turbo_off_30s_window_and_standard_interval(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "ui_preferences.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({
                    "turbo_sale": True, "sale_interval": 0.15,
                    "sale_window_seconds": 180, "sale_time": "12:45",
                }, fh)
            prefs = load_ui_preferences(path)
        self.assertFalse(prefs["turbo_sale"])
        self.assertEqual(prefs["sale_interval"], STANDARD_SALE_MIN_INTERVAL)
        self.assertEqual(prefs["sale_window_seconds"], 30.0)
        self.assertEqual(prefs["sale_time"], "12:45")
        self.assertEqual(prefs["prefs_version"], 2)

    def test_versioned_prefs_roundtrip_keeps_explicit_turbo_choice(self):
        prefs = self._load({"turbo_sale": True, "sale_interval": 0.2, "sale_window_seconds": 90})
        self.assertTrue(prefs["turbo_sale"])
        self.assertEqual(prefs["sale_interval"], 0.2)
        self.assertEqual(prefs["sale_window_seconds"], 90.0)

    def test_explicit_turbo_choice_is_respected_and_validated(self):
        prefs = self._load({"turbo_sale": False, "sale_interval": 3.5})
        self.assertFalse(prefs["turbo_sale"])
        self.assertEqual(prefs["sale_interval"], 3.5)
        prefs = self._load({"turbo_sale": True, "sale_interval": 0.1})
        self.assertTrue(prefs["turbo_sale"])
        self.assertEqual(prefs["sale_interval"], 0.1)
        prefs = self._load({"turbo_sale": True, "sale_interval": 0.05})
        self.assertEqual(prefs["sale_interval"], TURBO_SALE_DEFAULT_INTERVAL)
        prefs = self._load({"turbo_sale": False, "sale_interval": 0.5})
        self.assertEqual(prefs["sale_interval"], STANDARD_SALE_MIN_INTERVAL)

    def test_roundtrip_keeps_turbo_choice_and_subsecond_interval(self):
        prefs = self._load({"turbo_sale": True, "sale_interval": 0.25})
        self.assertTrue(prefs["turbo_sale"])
        self.assertEqual(prefs["sale_interval"], 0.25)


class TurboSaleBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.journal = OrderJournal(os.path.join(self.tmp.name, "orders.db"))
        self.target = TripTarget(
            "北京南", "上海虹桥", "VNP", "AOH", "2099-01-20",
            seats=("二等座",), passengers=("张三",),
            sale_time="12:45", presale_days=15, max_retry=3,
        )
        self.sale_epoch = sale_start_epoch(self.target)

    def tearDown(self):
        self.tmp.cleanup()

    def _runner(self, policy, clock=None, mode=MODE_SALE, session_factory=None):
        clock = clock or FakeClock(self.sale_epoch + 1.0)
        job = RunnerJob("测试账号", "cookie", self.target, mode)
        event = RecordingStopEvent(clock)
        kwargs = {}
        if session_factory is not None:
            kwargs["session_factory"] = session_factory
        runner = AccountRunner(
            job, policy, DummyNotifier(), self.journal, CommitGate(True),
            CriticalTracker(), event, clock=clock, **kwargs,
        )
        return runner, event


class TurboSessionPacingTest(TurboSaleBase):
    def test_turbo_sale_session_uses_tight_serial_intervals(self):
        policy = RuntimePolicy(
            poll_interval=4.0, jitter=0.0, sale_interval=0.3,
            turbo_sale=True, turbo_transaction_gap=0.08,
        )
        runner, _ = self._runner(policy)
        sess = runner.session_factory("cookie")
        try:
            # 常规串行会话：单站 0.3 秒，请求间距按 sale_interval × 0.85 收紧。
            expected = max(TURBO_MIN_REQUEST_GAP, 0.3 * TURBO_BACKGROUND_FACTOR)
            self.assertAlmostEqual(
                sess.background_interval, expected, places=6,
            )
            self.assertAlmostEqual(sess.transaction_interval, 0.08, places=6)
            self.assertLess(sess.background_interval, 0.3)
        finally:
            sess.close()

    def test_multi_route_session_splits_request_gap_to_keep_round_cadence(self):
        self.target = TripTarget(
            "北京南", "上海虹桥", "VNP", "AOH", "2099-01-20",
            from_options=(("北京南", "VNP"), ("北京西", "BXP")),
            seats=("二等座",), passengers=("张三",), sale_time="12:45",
        )
        policy = RuntimePolicy(
            poll_interval=4.0, jitter=0.0, sale_interval=0.2,
            turbo_sale=True,
        )
        runner, _ = self._runner(policy)
        self.assertEqual(len(self.target.route_options()), 2)
        sess = runner.session_factory("cookie")
        try:
            expected = max(TURBO_MIN_REQUEST_GAP, 0.2 * TURBO_BACKGROUND_FACTOR / 2)
            self.assertAlmostEqual(sess.background_interval, expected, places=6)
            self.assertAlmostEqual(sess.transaction_interval, 0.05, places=6)
            self.assertLess(sess.background_interval, 0.1)
        finally:
            sess.close()

    def test_turbo_flag_does_not_change_non_sale_modes(self):
        policy = RuntimePolicy(
            poll_interval=4.0, jitter=0.0, sale_interval=0.3,
            turbo_sale=True, turbo_transaction_gap=0.08,
        )
        runner, _ = self._runner(policy, mode=MODE_BUY)
        sess = runner.session_factory("cookie")
        try:
            self.assertAlmostEqual(sess.background_interval, 2.4, places=6)
            self.assertAlmostEqual(sess.transaction_interval, 0.3, places=6)
        finally:
            sess.close()

    def test_standard_sale_mode_keeps_old_session_intervals(self):
        policy = RuntimePolicy(
            poll_interval=4.0, jitter=0.0, sale_interval=3.0, turbo_sale=False,
        )
        runner, _ = self._runner(policy)
        sess = runner.session_factory("cookie")
        try:
            self.assertAlmostEqual(sess.background_interval, 2.4, places=6)
            self.assertAlmostEqual(sess.transaction_interval, 0.3, places=6)
        finally:
            sess.close()

    def test_rail_session_accepts_subsecond_intervals(self):
        sess = RailSession(min_interval=0.05, transaction_interval=0.03)
        try:
            self.assertAlmostEqual(sess.background_interval, 0.05, places=6)
            self.assertAlmostEqual(sess.transaction_interval, 0.03, places=6)
        finally:
            sess.close()


class TurboPollPeriodTest(TurboSaleBase):
    def test_turbo_sprint_period_drops_three_second_floor(self):
        clock = FakeClock(self.sale_epoch + 0.2)
        policy = RuntimePolicy(
            poll_interval=4.0, jitter=0.0, sale_interval=0.3,
            sale_window_seconds=10.0, turbo_sale=True,
        )
        runner, _ = self._runner(policy, clock)
        runner._sale_epoch = self.sale_epoch
        with patch("engine.random.uniform", return_value=1.0), patch(
            "engine.time.monotonic", return_value=100.0
        ):
            self.assertAlmostEqual(runner._poll_period(), 0.3, places=6)
            self.assertTrue(runner._sale_start_logged)
            clock.current = self.sale_epoch + 11.0
            self.assertAlmostEqual(runner._poll_period(), 4.0, places=6)
            self.assertTrue(runner._sale_end_logged)

    def test_standard_sale_period_still_has_three_second_floor(self):
        clock = FakeClock(self.sale_epoch + 0.2)
        policy = RuntimePolicy(
            poll_interval=4.0, jitter=0.0, sale_interval=3.0,
            sale_window_seconds=10.0, turbo_sale=False,
        )
        runner, _ = self._runner(policy, clock)
        runner._sale_epoch = self.sale_epoch
        with patch("engine.random.uniform", return_value=1.0):
            self.assertAlmostEqual(runner._poll_period(), 3.0, places=6)

    def test_turbo_period_uses_risk_cooldown_floor(self):
        clock = FakeClock(self.sale_epoch + 0.2)
        policy = RuntimePolicy(
            poll_interval=4.0, jitter=0.0, sale_interval=0.3,
            sale_window_seconds=30.0, turbo_sale=True,
        )
        runner, _ = self._runner(policy, clock)
        runner._sale_epoch = self.sale_epoch
        with patch("engine.time.monotonic", return_value=50.0):
            runner._note_turbo_backoff(4.0)
            self.assertAlmostEqual(
                runner._risk_cooldown_until, 50.0 + 4.0 + TURBO_RISK_HOLD_SECONDS,
            )
            with patch("engine.random.uniform", return_value=1.0):
                self.assertAlmostEqual(
                    runner._poll_period(), TURBO_RISK_MIN_PERIOD, places=6,
                )
        with patch("engine.time.monotonic", return_value=50.0 + 14.1):
            with patch("engine.random.uniform", return_value=1.0):
                self.assertAlmostEqual(runner._poll_period(), 0.3, places=6)

    def test_standard_mode_ignores_turbo_backoff_helper(self):
        policy = RuntimePolicy(poll_interval=4.0, jitter=0.0, sale_interval=3.0)
        runner, _ = self._runner(policy, FakeClock(self.sale_epoch + 1.0))
        runner._note_turbo_backoff(4.0)
        self.assertEqual(runner._risk_cooldown_until, 0.0)

    def test_before_sale_poll_period_is_normal_for_both_modes(self):
        policy = RuntimePolicy(
            poll_interval=4.0, jitter=0.0, sale_interval=3.0, turbo_sale=False,
        )
        clock = FakeClock(self.sale_epoch - 0.45)
        runner, _ = self._runner(policy, clock)
        runner._sale_epoch = self.sale_epoch
        with patch("engine.random.uniform", return_value=1.0):
            self.assertAlmostEqual(runner._poll_period(), 4.0, places=6)
        turbo_policy = RuntimePolicy(
            poll_interval=4.0, jitter=0.0, sale_interval=0.2, turbo_sale=True,
        )
        turbo_runner, _ = self._runner(turbo_policy, FakeClock(self.sale_epoch - 0.45))
        turbo_runner._sale_epoch = self.sale_epoch
        with patch("engine.random.uniform", return_value=1.0):
            self.assertAlmostEqual(turbo_runner._poll_period(), 4.0, places=6)

    def test_turbo_schedule_wait_pulls_next_round_to_burst_prewarm_start(self):
        policy = RuntimePolicy(
            poll_interval=4.0, jitter=0.0, sale_interval=0.2, turbo_sale=True,
        )
        lead_total = TURBO_BURST_BEFORE + TURBO_BURST_PREWARM_LEAD
        clock = FakeClock(self.sale_epoch - lead_total - 1.2)
        runner, _ = self._runner(policy, clock)
        runner._sale_epoch = self.sale_epoch
        # 本轮已耗时 0.5 秒，按 4 秒周期下一轮本应在 3.5 秒后（越过开售）；
        # 极速模式应只等到边界探测预热起点。
        expected_wait = 1.2
        with patch("engine.time.monotonic", return_value=100.5):
            wait, elapsed, aligned = runner._schedule_wait(100.0, 100.0, 4.0)
        self.assertAlmostEqual(elapsed, 0.5)
        self.assertAlmostEqual(wait, expected_wait, places=6)
        self.assertTrue(aligned)

    def test_turbo_schedule_wait_inside_burst_window_caps_to_sale(self):
        policy = RuntimePolicy(
            poll_interval=4.0, jitter=0.0, sale_interval=0.2, turbo_sale=True,
        )
        clock = FakeClock(self.sale_epoch - 0.05)
        runner, _ = self._runner(policy, clock)
        runner._sale_epoch = self.sale_epoch
        with patch("engine.time.monotonic", return_value=100.0):
            wait, elapsed, aligned = runner._schedule_wait(100.0, 100.0, 0.2)
        self.assertAlmostEqual(elapsed, 0.0)
        self.assertAlmostEqual(wait, 0.05, places=6)
        self.assertTrue(aligned)

    def test_challenge_cooldown_falls_back_to_normal_poll_interval(self):
        policy = RuntimePolicy(
            poll_interval=4.0, jitter=0.0, sale_interval=0.15,
            sale_window_seconds=60.0, turbo_sale=True,
        )
        runner, _ = self._runner(policy, FakeClock(self.sale_epoch + 1.0))
        runner._sale_epoch = self.sale_epoch
        ordinary, _ = self._runner(policy, FakeClock(self.sale_epoch + 1.0))
        ordinary._sale_epoch = self.sale_epoch
        with patch("engine.random.uniform", return_value=1.0), patch(
            "engine.time.monotonic", return_value=100.0
        ):
            runner._note_turbo_backoff(3.0, challenge=True)
            ordinary._note_turbo_backoff(3.0)
            # HTML 挑战：冷却期内退回普通 poll_interval 4.0 秒，不保持 1 秒低速探测。
            self.assertAlmostEqual(runner._poll_period(), 4.0, places=6)
            # 普通 429/网络退避仍保持既有最快 1.0 秒保护。
            self.assertAlmostEqual(ordinary._poll_period(), TURBO_RISK_MIN_PERIOD, places=6)


class TurboOrderChainTest(TurboSaleBase):
    @staticmethod
    def _order_patches():
        return {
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

    def _run_order(self, policy):
        runner, _ = self._runner(policy)
        runner._prefetched_baseline = frozenset({"OLD"})
        patches = self._order_patches()
        with patch.multiple("engine", **patches):
            outcome = runner._execute_order(SimpleSession(), {"train_code": "G1"}, "二等座")
        self.assertEqual(outcome.kind, OUTCOME_ORDERED)
        return patches["wait_order"]

    def test_turbo_sale_uses_fast_wait_order_polling(self):
        policy = RuntimePolicy(
            poll_interval=4.0, jitter=0.0, sale_interval=0.3, turbo_sale=True,
            order_wait_timeout=5.0,
        )
        wait = self._run_order(policy)
        self.assertEqual(wait.call_args.kwargs["min_poll_interval"], TURBO_WAIT_POLL_INTERVAL)

    def test_standard_sale_keeps_legacy_wait_order_polling(self):
        policy = RuntimePolicy(
            poll_interval=4.0, jitter=0.0, sale_interval=3.0, turbo_sale=False,
            order_wait_timeout=5.0,
        )
        wait = self._run_order(policy)
        self.assertEqual(wait.call_args.kwargs["min_poll_interval"], 0.5)

    def test_wait_order_zero_wait_time_uses_requested_minimum(self):
        class FakeWaitSession:
            def __init__(self):
                self.responses = iter([
                    {"status": True, "data": {"waitTime": 0}},
                    {"status": True, "data": {"orderId": "E901"}},
                ])

            def get(self, url, params=None, priority=None):
                from tests.helpers import make_response
                return make_response(json_body=next(self.responses))

        with patch("order.time.sleep") as sleep:
            self.assertEqual(
                wait_order(FakeWaitSession(), timeout=5, min_poll_interval=0.2), "E901",
            )
        sleep.assert_called_once_with(0.2)
        with patch("order.time.sleep") as sleep:
            self.assertEqual(wait_order(FakeWaitSession(), timeout=5), "E901")
        sleep.assert_called_once_with(0.5)


class TurboRiskBackoffTest(TurboSaleBase):
    def test_rate_limit_triggers_exponential_backoff_then_slow_cooldown(self):
        clock = FakeClock(self.sale_epoch + 1.0)
        policy = RuntimePolicy(
            poll_interval=4.0, jitter=0.0, sale_interval=0.3,
            sale_window_seconds=60.0, turbo_sale=True,
        )
        runner, event = self._runner(policy, clock)
        runner._sale_epoch = self.sale_epoch
        query_mock = MagicMock(side_effect=[
            RateLimited("HTTP 429", retry_after=0.5), ([], ""), ([], ""),
        ])
        with patch.multiple(
            "engine",
            discover_query_path=MagicMock(return_value="https://example.invalid/query"),
            query=query_mock,
        ), patch("engine.random.uniform", return_value=1.0):
            outcome = runner._poll_loop(SimpleSession())
        self.assertEqual(outcome.kind, OUTCOME_EXHAUSTED)
        self.assertEqual(query_mock.call_count, 3)
        self.assertGreaterEqual(event.waits[0], 4.0)
        # _schedule_wait 会用目标周期减去本轮已经花掉的真实耗时；并行跑全量时每轮
        # 可能耗时几十毫秒，等待值会略小于 1.0，用 0.15s 容差断言“接近 1 秒”。
        self.assertAlmostEqual(event.waits[1], TURBO_RISK_MIN_PERIOD, delta=0.15)
        self.assertGreater(runner._risk_cooldown_until, time.monotonic())


class TurboMultiRouteSchedulingTest(TurboSaleBase):
    def _multi_runner(self, *, max_retry=2, clock=None):
        self.target = TripTarget(
            "北京南", "上海虹桥", "VNP", "AOH", "2099-01-20",
            from_options=(("北京南", "VNP"), ("北京西", "BXP")),
            trains=("G1",), seats=("二等座",), passengers=("张三",),
            max_retry=max_retry, sale_time="12:45", presale_days=15,
        )
        policy = RuntimePolicy(
            poll_interval=4.0, jitter=0.0, sale_interval=0.2,
            sale_window_seconds=60.0, turbo_sale=True,
        )
        runner, event = self._runner(
            policy, clock or FakeClock(self.sale_epoch + 0.5),
        )
        runner._sale_epoch = self.sale_epoch
        runner._sale_start_logged = True
        runner._sale_end_logged = False
        runner._boundary_burst_done = True  # 这些用例只测常规极速轮询，不触发边界 burst
        runner._query_url = "https://example.invalid/querySandbox"
        runner._execute_order = MagicMock(
            return_value=RunOutcome(OUTCOME_ORDERED, order_ids=("E_SANDBOX",))
        )
        return runner, event

    @staticmethod
    def _ticket(secret, *, from_code="VNP", to_code="AOH"):
        return {
            "train_no": "5l000G1", "train_code": "G1",
            "from_code": from_code, "to_code": to_code,
            "start_time": "09:00", "arrive_time": "13:00", "duration": "04:00",
            "can_buy": "Y", "secret_str": secret,
            "seats": {"二等座": 5}, "seat_status": {"二等座": "5"},
            "button_text": "预订",
        }

    def test_primary_route_hit_skips_backup_query(self):
        runner, _ = self._multi_runner()
        runner._turbo_round_index = 0  # 第一轮本应包含备选组合
        query_mock = MagicMock(return_value=([self._ticket("primary-secret")], ""))
        with patch.multiple("engine", query=query_mock):
            outcome = runner._poll_loop(SimpleSession())
        self.assertEqual(outcome.kind, OUTCOME_ORDERED)
        self.assertEqual(query_mock.call_count, 1)
        self.assertEqual(query_mock.call_args.args[2], "VNP")
        order_call = runner._execute_order.call_args
        route = order_call.kwargs.get("route") or order_call.args[3]
        self.assertEqual(route.from_code, "VNP")

    def test_backup_route_is_queried_on_first_sprint_round(self):
        runner, _ = self._multi_runner()
        runner._turbo_round_index = 0

        def side_effect(sess, train_date, from_code, to_code, url):
            if from_code == "VNP":
                return [], ""
            return [self._ticket("backup-secret", from_code="BXP")], ""

        query_mock = MagicMock(side_effect=side_effect)
        with patch.multiple("engine", query=query_mock):
            outcome = runner._poll_loop(SimpleSession())
        self.assertEqual(outcome.kind, OUTCOME_ORDERED)
        self.assertEqual(query_mock.call_count, 2)
        order_call = runner._execute_order.call_args
        route = order_call.kwargs.get("route") or order_call.args[3]
        self.assertEqual(route.from_code, "BXP")

    def test_non_backup_rounds_only_query_primary(self):
        runner, _ = self._multi_runner(max_retry=2)
        runner._turbo_round_index = 1  # 下一次进入循环变为 2，不是备选轮
        query_mock = MagicMock(return_value=([], ""))
        with patch.multiple("engine", query=query_mock):
            outcome = runner._poll_loop(SimpleSession())
        self.assertEqual(outcome.kind, OUTCOME_EXHAUSTED)
        self.assertEqual(query_mock.call_count, 2)
        self.assertEqual(
            [call.args[2] for call in query_mock.call_args_list], ["VNP", "VNP"],
        )
        self.assertNotEqual(2 % TURBO_BACKUP_EVERY, 1)

    def test_backup_candidate_from_primary_forces_matching_secret_query(self):
        runner, _ = self._multi_runner()
        runner._turbo_round_index = 1  # 下一轮 index=2，本来不查备选

        def side_effect(sess, train_date, from_code, to_code, url):
            if from_code == "VNP":
                return [self._ticket(
                    "secret-from-primary-query", from_code="BXP",
                )], ""
            return [self._ticket(
                "secret-from-backup-query", from_code="BXP",
            )], ""

        query_mock = MagicMock(side_effect=side_effect)
        with patch.multiple("engine", query=query_mock):
            outcome = runner._poll_loop(SimpleSession())
        self.assertEqual(outcome.kind, OUTCOME_ORDERED)
        self.assertEqual(query_mock.call_count, 2)
        self.assertEqual(
            [call.args[2] for call in query_mock.call_args_list], ["VNP", "BXP"],
        )
        order_call = runner._execute_order.call_args
        hit = order_call.args[1]
        route = order_call.kwargs.get("route") or order_call.args[3]
        self.assertEqual(hit["secret_str"], "secret-from-backup-query")
        self.assertEqual(route.from_code, "BXP")


class PreciseClockEstimatorTest(unittest.TestCase):
    def test_date_edge_midpoint_estimator(self):
        records = [
            {"sent": 99.98, "recv": 100.08, "date_epoch": 999.0},   # mid 100.030
            {"sent": 100.03, "recv": 100.13, "date_epoch": 1000.0}, # mid 100.080
        ]
        result = estimate_date_edge_offset(records, 1000.0)
        self.assertIsNotNone(result)
        # 边界取 (100.030 + 100.080)/2 = 100.055；偏差 = 1000 - 100.055。
        self.assertAlmostEqual(result["offset"], 1000.0 - 100.055, places=6)
        self.assertAlmostEqual(result["gap"], 0.050, places=6)
        self.assertAlmostEqual(result["rtt"], 0.100, places=6)
        self.assertAlmostEqual(result["samples"], 2)

    def test_date_edge_requires_both_sides(self):
        self.assertIsNone(estimate_date_edge_offset([], 1000.0))
        self.assertIsNone(estimate_date_edge_offset([
            {"sent": 99.9, "recv": 100.0, "date_epoch": 999.0},
        ], 1000.0))
        self.assertIsNone(estimate_date_edge_offset([
            {"sent": 100.0, "recv": 100.1, "date_epoch": 1000.0},
        ], 1000.0))

    def test_date_edge_uses_conservative_bracket_when_midpoints_overlap(self):
        # 旧 Date 响应很慢（中点 100.15）晚于新 Date 快响应（中点 100.10）：
        # 中点法会交叉，应回退到 [max(旧 sent)=100.00, min(新 recv)=100.15] 的保守边界。
        records = [
            {"sent": 100.00, "recv": 100.30, "date_epoch": 999.0},
            {"sent": 100.05, "recv": 100.15, "date_epoch": 1000.0},
        ]
        result = estimate_date_edge_offset(records, 1000.0)
        self.assertIsNotNone(result)
        self.assertEqual(result["method"], "conservative_bracket")
        self.assertAlmostEqual(result["gap"], 0.15, places=6)
        self.assertAlmostEqual(result["offset"], 1000.0 - 100.075, places=6)
        self.assertAlmostEqual(result["uncertainty"], 0.075, places=6)


class FakeProbeSession:
    def __init__(self, slot, responder):
        self.slot = slot
        self.responder = responder
        self.calls = []
        self.closed = False
        self.background_interval = 0.5
        self.last_send_wall = 0.0

    def get(self, url, params=None, priority=None, **_kwargs):
        if "leftTicket/init" in str(url):
            return make_response(
                text="<script>var CLeftTicketUrl = 'leftTicket/queryG';</script>",
                headers={"Content-Type": "text/html"},
            )
        self.calls.append((str(url), dict(params or {})))
        return self.responder(self.slot, len(self.calls), params)

    def close(self):
        self.closed = True


class TurboBoundaryBurstTest(TurboSaleBase):
    _SMALL_BURST = dict(
        TURBO_BURST_BEFORE=0.0, TURBO_BURST_AFTER=0.12,
        TURBO_BURST_PREWARM_LEAD=0.0, TURBO_BURST_CONNECTIONS=4,
        TURBO_BURST_STAGGER=0.025,
    )

    def _burst_runner(self, responder, mode=MODE_SALE, clock=None):
        policy = RuntimePolicy(
            poll_interval=4.0, jitter=0.0, sale_interval=0.2,
            sale_window_seconds=60.0, turbo_sale=True,
        )
        sessions = []

        def factory(cookie):
            sess = FakeProbeSession(len(sessions), responder)
            sessions.append(sess)
            return sess

        runner, _ = self._runner(
            policy, clock or FakeClock(self.sale_epoch), mode=mode, session_factory=factory,
        )
        runner._sale_epoch = self.sale_epoch
        # 查询地址白名单只允许 12306 官方 HTTPS 域名；测试夹具用官方形态的占位主机，
        # 真实网络请求仍由 FakeProbeSession 的 responder 拦截，不会访问外网。
        runner._query_url = "https://kyfw.12306.cn/otn/leftTicket/queryG"
        runner._sale_start_logged = True
        runner._execute_order = MagicMock(
            return_value=RunOutcome(OUTCOME_ORDERED, order_ids=("E_BURST",))
        )
        return runner, sessions

    def test_burst_hit_stops_other_probes_and_orders_immediately(self):
        def responder(slot, call_no, params):
            if slot == 1 and call_no == 1:
                return make_response(json_body={
                    "status": True,
                    "data": {"result": [make_ticket_field_row()], "c_url": ""},
                })
            return make_response(json_body={
                "status": True, "data": {"result": [], "c_url": ""},
            })

        runner, sessions = self._burst_runner(responder)
        route = runner.target.route_options()[0]
        with patch.multiple("engine", **self._SMALL_BURST):
            result = runner._maybe_run_boundary_burst(
                SimpleSession(), runner.target.route_options(),
                {(route.from_code, route.to_code): route}, 1,
            )
        self.assertIsNotNone(result)
        self.assertEqual(result["outcome"].kind, OUTCOME_ORDERED)
        self.assertEqual(len(sessions), 4)
        # 探测 0 在 slot0@0ms、探测 1 在 slot1@25ms 命中；后续探测不再发出。
        query_calls = sum(len(sess.calls) for sess in sessions)
        self.assertEqual(query_calls, 2)
        self.assertTrue(all(sess.closed for sess in sessions))
        order_call = runner._execute_order.call_args
        self.assertIs(order_call.args[0], sessions[1])
        self.assertEqual(order_call.args[1]["train_code"], "G1")
        self.assertTrue(runner._boundary_burst_done)
        self.assertTrue(any(
            event["event"] == "boundary_burst_hit" for event in runner.timeline.events
        ))

    def test_observe_mode_burst_hit_records_would_hit_without_ordering(self):
        def responder(slot, call_no, params):
            if slot == 1 and call_no == 1:
                return make_response(json_body={
                    "status": True,
                    "data": {"result": [make_ticket_field_row()], "c_url": ""},
                })
            return make_response(json_body={
                "status": True, "data": {"result": [], "c_url": ""},
            })

        runner, sessions = self._burst_runner(responder, mode=MODE_OBSERVE)
        route = runner.target.route_options()[0]
        with patch.multiple("engine", **self._SMALL_BURST):
            result = runner._maybe_run_boundary_burst(
                SimpleSession(), runner.target.route_options(),
                {(route.from_code, route.to_code): route}, 1,
            )
        # 观测模式命中后返回 None 继续常规观测轮询，绝不进入 _execute_order。
        self.assertIsNone(result)
        self.assertFalse(runner._execute_order.called)
        self.assertTrue(all(sess.closed for sess in sessions))
        self.assertTrue(runner._telemetry_state["order"]["would_hit"])
        self.assertTrue(runner._telemetry_state["order"]["hit_train"])
        self.assertTrue(any(
            event["event"] == "would_hit" for event in runner.timeline.events
        ))
        self.assertFalse(any(
            event["event"].startswith("order_") for event in runner.timeline.events
        ))

    def test_late_boundary_window_is_skipped_not_shifted(self):
        runner, sessions = self._burst_runner(
            lambda slot, call_no, params: make_response(json_body={
                "status": True, "data": {"result": [], "c_url": ""},
            }),
            clock=FakeClock(self.sale_epoch + 5.0),
        )
        route = runner.target.route_options()[0]
        with patch.multiple("engine", **self._SMALL_BURST):
            result = runner._maybe_run_boundary_burst(
                SimpleSession(), runner.target.route_options(),
                {(route.from_code, route.to_code): route}, 1,
            )
        self.assertIsNone(result)
        self.assertFalse(runner._execute_order.called)
        self.assertTrue(runner._boundary_burst_done)
        self.assertTrue(any(
            event["event"] == "boundary_burst_skipped"
            and event["fields"].get("reason") == "window_already_passed"
            for event in runner.timeline.events
        ))
        # 预热了 4 条假连接，但过期窗口不再发任何探测请求。
        self.assertTrue(all(not sess.calls for sess in sessions))

    def test_burst_prewarm_runs_in_parallel_within_budget(self):
        class SlowWarmSession:
            def __init__(self):
                self.closed = False

            def get(self, url, params=None, priority=None, **_kwargs):
                time.sleep(0.10)
                return make_response(text="<script>var CLeftTicketUrl = 'leftTicket/queryG';</script>")

            def close(self):
                self.closed = True

        runner, _ = self._burst_runner(
            lambda slot, call_no, params: make_response(json_body={
                "status": True, "data": {"result": [], "c_url": ""},
            })
        )
        runner._burst_sessions_ready = False
        runner._new_probe_sessions = lambda sess, count: [SlowWarmSession() for _ in range(count)]
        started = time.monotonic()
        with patch.multiple(
            "engine", TURBO_BURST_PREWARM_LEAD=1.0, TURBO_BURST_BEFORE=0.0,
            TURBO_BURST_CONNECTIONS=4,
        ):
            sessions = runner._prepare_burst_sessions(SimpleSession())
        elapsed = time.monotonic() - started
        # 串行需要 0.40s；并行应在 ~0.10s 完成，且在 0.4s 预算内全部就绪。
        self.assertEqual(len(sessions), 4)
        self.assertLess(elapsed, 0.32)

    def test_expired_probe_slots_are_skipped_not_sent(self):
        runner, sessions = self._burst_runner(
            lambda slot, call_no, params: make_response(json_body={
                "status": True, "data": {"result": [], "c_url": ""},
            })
        )
        route = runner.target.route_options()[0]
        now = time.monotonic()
        state, threads, _stop = runner._run_boundary_burst_probes(
            sessions, route, 1, now - 5.0, skip_before_mono=now,
        )
        for thread in threads:
            thread.join(1.0)
        self.assertEqual(state["started"], 0)
        self.assertTrue(all(not sess.calls for sess in sessions))

    def test_burst_without_hit_sends_all_staggered_probes_and_returns_none(self):
        def responder(slot, call_no, params):
            return make_response(json_body={
                "status": True, "data": {"result": [], "c_url": ""},
            })

        runner, sessions = self._burst_runner(responder)
        route = runner.target.route_options()[0]
        with patch.multiple("engine", **self._SMALL_BURST):
            result = runner._maybe_run_boundary_burst(
                SimpleSession(), runner.target.route_options(),
                {(route.from_code, route.to_code): route}, 1,
            )
        self.assertIsNone(result)
        self.assertTrue(runner._boundary_burst_done)
        self.assertTrue(all(sess.closed for sess in sessions))
        # 窗口 0.12s / 25ms => 6 个探测（slot0: 0,100；slot1: 25,125；slot2: 50；slot3: 75）。
        self.assertEqual(sum(len(sess.calls) for sess in sessions), 6)
        self.assertEqual([len(sess.calls) for sess in sessions], [2, 2, 1, 1])
        self.assertFalse(runner._execute_order.called)
        self.assertTrue(any(
            event["event"] == "boundary_burst_done" for event in runner.timeline.events
        ))

    def test_burst_429_aborts_and_raises_rate_limited(self):
        def responder(slot, call_no, params):
            if slot == 1 and call_no == 1:
                return make_response(status=429, json_body={"status": False})
            return make_response(json_body={
                "status": True, "data": {"result": [], "c_url": ""},
            })

        runner, sessions = self._burst_runner(responder)
        route = runner.target.route_options()[0]
        with patch.multiple("engine", **self._SMALL_BURST):
            with self.assertRaises(RateLimited):
                runner._maybe_run_boundary_burst(
                    SimpleSession(), runner.target.route_options(),
                    {(route.from_code, route.to_code): route}, 1,
                )
        self.assertTrue(runner._boundary_burst_done)
        self.assertTrue(all(sess.closed for sess in sessions))
        self.assertFalse(runner._execute_order.called)

    def test_burst_skipped_during_risk_cooldown(self):
        runner, sessions = self._burst_runner(
            lambda slot, call_no, params: make_response(json_body={
                "status": True, "data": {"result": [], "c_url": ""},
            })
        )
        runner._risk_cooldown_until = time.monotonic() + 100.0
        route = runner.target.route_options()[0]
        with patch.multiple("engine", **self._SMALL_BURST):
            result = runner._maybe_run_boundary_burst(
                SimpleSession(), runner.target.route_options(),
                {(route.from_code, route.to_code): route}, 1,
            )
        self.assertIsNone(result)
        self.assertTrue(runner._boundary_burst_done)
        self.assertEqual(sessions, [])


class TurboToggleRestoreTest(unittest.TestCase):
    class _Var:
        def __init__(self, value):
            self.value = value

        def get(self):
            return self.value

        def set(self, value):
            self.value = value

    def _dialog(self, turbo, interval, app=None):
        fake = SimpleNamespace(
            turbo_var=self._Var(turbo),
            interval_var=self._Var(str(interval)),
            interval_spin=MagicMock(),
            _update_plan=MagicMock(),
            app=app or SimpleNamespace(),
        )
        return fake

    def test_rechecking_turbo_restores_last_fast_interval(self):
        from app import SaleModeDialog
        app = SimpleNamespace()
        fake = self._dialog(True, "0.2", app)
        fake._last_turbo_interval = "0.2"
        # 取消勾选：切标准 3 秒，并记住 0.2 秒。
        fake.turbo_var.set(False)
        SaleModeDialog._on_turbo_toggle(fake)
        self.assertEqual(fake.interval_var.get(), "3")
        self.assertEqual(app._last_turbo_interval, "0.2")
        # 同一次打开中重新勾选：应立即恢复 0.2 秒，而不是停在 3 秒。
        fake.turbo_var.set(True)
        SaleModeDialog._on_turbo_toggle(fake)
        self.assertEqual(fake.interval_var.get(), "0.2")
        self.assertEqual(fake.interval_spin.configure.call_args.kwargs["from_"], 0.1)

    def test_checking_turbo_from_standard_prefs_uses_fast_default(self):
        from app import SaleModeDialog
        from domain import TURBO_SALE_DEFAULT_INTERVAL
        fake = self._dialog(False, "3", SimpleNamespace())
        fake._last_turbo_interval = "%g" % TURBO_SALE_DEFAULT_INTERVAL
        fake.turbo_var.set(True)
        SaleModeDialog._on_turbo_toggle(fake)
        self.assertEqual(fake.interval_var.get(), "%g" % TURBO_SALE_DEFAULT_INTERVAL)

    def test_standard_mode_clamps_subsecond_interval_to_three_seconds(self):
        from app import SaleModeDialog
        fake = self._dialog(True, "0.15", SimpleNamespace())
        fake._last_turbo_interval = "0.15"
        fake.turbo_var.set(False)
        SaleModeDialog._on_turbo_toggle(fake)
        self.assertEqual(fake.interval_var.get(), "3")


if __name__ == "__main__":
    unittest.main()
