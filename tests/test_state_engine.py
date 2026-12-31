# -*- coding: utf-8 -*-
import os
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from unittest.mock import MagicMock, patch

from domain import (
    MODE_BUY, MODE_WATCH, OUTCOME_AUTH, OUTCOME_EXHAUSTED, OUTCOME_ORDERED,
    OUTCOME_RETRYABLE, OUTCOME_STOPPED, OUTCOME_UNCERTAIN, RunOutcome,
    RunnerJob, RuntimePolicy, TripTarget,
)
from engine import AccountRunner, CommitGate, CriticalTracker
from errors import AuthExpired, BusinessRejected, OrderStateError, OrderUncertain
from state import (
    OrderJournal, PHASE_CONFIRM_SENT, PHASE_ORDERED, PHASE_RETRYABLE_FAILED,
    PHASE_UNKNOWN,
)


class DummyNotifier:
    def __init__(self):
        self.messages = []

    def send(self, title, text):
        self.messages.append((title, text))
        return True


class SimpleSession:
    def __init__(self):
        self.bootstrap_calls = 0
        self.closed = False

    def bootstrap(self):
        self.bootstrap_calls += 1

    def close(self):
        self.closed = True


def make_target():
    return TripTarget(
        from_station="北京南", to_station="上海虹桥",
        from_code="VNP", to_code="AOH", train_date="2099-01-02",
        trains=("G1",), seats=("二等座",), passengers=("张三",),
        ticket_type="1", max_retry=2,
    )


def make_runner(journal, *, gate=None, stop_event=None, notifier=None):
    job = RunnerJob("测试账号", "cookie-value", make_target(), MODE_BUY)
    return AccountRunner(
        job,
        RuntimePolicy(poll_interval=3.0, order_wait_timeout=1.0),
        notifier or DummyNotifier(),
        journal,
        gate or CommitGate(True),
        CriticalTracker(),
        stop_event or threading.Event(),
        session_factory=lambda cookie: SimpleSession(),
    )


class JournalTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "orders.db")
        self.journal = OrderJournal(self.path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_unresolved_persists_and_manual_resolve(self):
        run_id = self.journal.create_run("测试账号", "target", "buy", "G1", "二等座")
        self.journal.update(run_id, PHASE_CONFIRM_SENT, baseline_ids=["OLD"], set_baseline=True)
        self.journal.update(run_id, PHASE_UNKNOWN, error="timeout")
        reopened = OrderJournal(self.path)
        unresolved = reopened.latest_unresolved("测试账号", "target")
        self.assertIsNotNone(unresolved)
        self.assertEqual(unresolved.id, run_id)
        self.assertEqual(unresolved.baseline_ids, ("OLD",))
        resolved = reopened.manual_resolve(run_id, no_order=True)
        self.assertEqual(resolved.phase, "RESOLVED_NO_ORDER")
        self.assertIsNone(reopened.latest_unresolved("测试账号", "target"))
        with self.assertRaises(OrderStateError):
            reopened.manual_resolve(run_id, no_order=True)

    def test_manual_resolve_ordered_requires_id(self):
        run_id = self.journal.create_run("测试账号", "target")
        self.journal.update(run_id, PHASE_UNKNOWN)
        with self.assertRaises(OrderStateError):
            self.journal.manual_resolve(run_id, no_order=False, order_id="")
        resolved = self.journal.manual_resolve(run_id, no_order=False, order_id="E100")
        self.assertEqual(resolved.phase, PHASE_ORDERED)
        self.assertEqual(resolved.order_ids, ("E100",))


class GateTest(unittest.TestCase):
    def test_only_one_account_can_commit(self):
        gate = CommitGate(True)
        self.assertTrue(gate.acquire("A"))
        self.assertEqual(gate.status, "committing")
        self.assertFalse(gate.acquire("B"))
        gate.release("A")
        self.assertEqual(gate.status, "open")
        self.assertTrue(gate.acquire("B"))
        gate.mark_ordered("B")
        self.assertEqual(gate.status, "won")
        self.assertFalse(gate.acquire("A"))

    def test_unknown_blocks_and_can_only_become_ordered_for_owner(self):
        gate = CommitGate(True)
        self.assertTrue(gate.acquire("A"))
        gate.mark_unknown("A")
        self.assertEqual(gate.status, "unknown")
        self.assertFalse(gate.acquire("B"))
        gate.mark_ordered("A")
        self.assertEqual(gate.status, "won")
        self.assertFalse(gate.acquire("B"))

    def test_pending_recovery_blocks_new_commits(self):
        gate = CommitGate(True)
        gate.add_pending_recovery("recovery:A")
        self.assertFalse(gate.acquire("B"))
        gate.remove_pending_recovery("recovery:A")
        self.assertTrue(gate.acquire("B"))

    def test_disabled_gate_allows_each_account(self):
        gate = CommitGate(False)
        self.assertTrue(gate.acquire("A"))
        self.assertTrue(gate.acquire("B"))
        self.assertEqual(gate.status, "disabled")


class OrderStateMachineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.journal = OrderJournal(os.path.join(self.tmp.name, "orders.db"))

    def tearDown(self):
        self.tmp.cleanup()

    def _patches(self, **overrides):
        values = {
            "query_unfinished_ids": MagicMock(return_value={"OLD"}),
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
            "probe_order_wait_once": MagicMock(return_value=("pending", "waitTime=5")),
        }
        values.update(overrides)
        return values

    def _call(self, runner, patches):
        with patch.multiple("engine", **patches):
            return runner._execute_order(SimpleSession(), {"train_code": "G1"}, "二等座")

    def test_confirm_timeout_reconciles_to_existing_order_without_reconfirm(self):
        patches = self._patches(
            query_unfinished_ids=MagicMock(side_effect=[{"OLD"}, {"OLD", "E900"}]),
            wait_order=MagicMock(side_effect=OrderUncertain("timeout")),
        )
        gate = CommitGate(True)
        critical = CriticalTracker()
        runner = make_runner(self.journal, gate=gate)
        runner.critical = critical
        outcome = self._call(runner, patches)
        self.assertEqual(outcome.kind, OUTCOME_ORDERED)
        self.assertTrue(outcome.reconciled)
        self.assertEqual(outcome.order_ids, ("E900",))
        self.assertEqual(patches["confirm"].call_count, 1)
        self.assertEqual(patches["submit_request"].call_count, 1)
        self.assertEqual(gate.status, "won")
        self.assertEqual(critical.active(), 0)
        run = self.journal.get(outcome.run_id)
        self.assertEqual(run.phase, PHASE_ORDERED)
        self.assertEqual(run.order_id, "E900")

    def test_timeout_with_no_visible_order_stays_unknown_and_restart_does_not_submit(self):
        first_gate = CommitGate(True)
        first = make_runner(self.journal, gate=first_gate)
        patches = self._patches(
            query_unfinished_ids=MagicMock(side_effect=[{"OLD"}, {"OLD"}]),
            wait_order=MagicMock(side_effect=OrderUncertain("timeout")),
        )
        outcome = self._call(first, patches)
        self.assertEqual(outcome.kind, OUTCOME_UNCERTAIN)
        self.assertEqual(first_gate.status, "unknown")
        unresolved = self.journal.latest_unresolved_for_account("测试账号")
        self.assertIsNotNone(unresolved)

        # 模拟进程重启：新 journal / gate / runner。必须只核对，不重提。
        reopened = OrderJournal(self.journal.path)
        second_gate = CommitGate(True)
        second_gate.add_pending_recovery("recovery:" + RunnerJob(
            "测试账号", "cookie-value", make_target(), MODE_BUY
        ).job_id)
        second = make_runner(reopened, gate=second_gate)
        submit = MagicMock()
        confirm = MagicMock()
        with patch.multiple(
            "engine",
            query_unfinished_ids=MagicMock(return_value={"OLD"}),
            submit_request=submit,
            confirm=confirm,
        ):
            second_outcome = second.run()
        self.assertEqual(second_outcome.kind, OUTCOME_UNCERTAIN)
        submit.assert_not_called()
        confirm.assert_not_called()
        self.assertEqual(second_gate.status, "unknown")
        self.assertEqual(reopened.get(unresolved.id).phase, PHASE_UNKNOWN)

    def test_confirm_explicit_business_failure_releases_gate_and_is_retryable(self):
        patches = self._patches(
            query_unfinished_ids=MagicMock(return_value={"OLD"}),
            confirm=MagicMock(side_effect=BusinessRejected("余票不足", step="confirm")),
        )
        gate = CommitGate(True)
        runner = make_runner(self.journal, gate=gate)
        outcome = self._call(runner, patches)
        self.assertEqual(outcome.kind, OUTCOME_RETRYABLE)
        self.assertEqual(gate.status, "open")
        self.assertIsNone(self.journal.latest_unresolved_for_account("测试账号"))
        self.assertEqual(self.journal.get(outcome.run_id).phase, PHASE_RETRYABLE_FAILED)
        patches["wait_order"].assert_not_called()

    def test_wait_timeout_probe_no_order_releases_gate_and_is_retryable(self):
        patches = self._patches(
            wait_order=MagicMock(side_effect=OrderUncertain("timeout")),
            probe_order_wait_once=MagicMock(return_value=("no_order", "排队结束")),
        )
        gate = CommitGate(True)
        runner = make_runner(self.journal, gate=gate)
        outcome = self._call(runner, patches)
        self.assertEqual(outcome.kind, OUTCOME_RETRYABLE)
        self.assertIn("排队结束但未生成订单", outcome.message)
        self.assertEqual(gate.status, "open")
        self.assertEqual(self.journal.get(outcome.run_id).phase, PHASE_RETRYABLE_FAILED)
        self.assertIsNotNone(outcome.wait_order_seconds)
        self.assertEqual(outcome.wait_timeout_seconds, 1.0)
        self.assertEqual(patches["probe_order_wait_once"].call_count, 1)
        self.assertEqual(patches["confirm"].call_count, 1)

    def test_wait_timeout_probe_order_id_marks_ordered_without_unfinished_recheck(self):
        patches = self._patches(
            wait_order=MagicMock(side_effect=OrderUncertain("timeout")),
            probe_order_wait_once=MagicMock(return_value=("ordered", "E901")),
        )
        gate = CommitGate(True)
        runner = make_runner(self.journal, gate=gate)
        outcome = self._call(runner, patches)
        self.assertEqual(outcome.kind, OUTCOME_ORDERED)
        self.assertEqual(outcome.order_ids, ("E901",))
        self.assertEqual(gate.status, "won")
        self.assertEqual(patches["query_unfinished_ids"].call_count, 1)
        self.assertEqual(patches["probe_order_wait_once"].call_count, 1)
        self.assertIsNotNone(outcome.wait_order_seconds)
        self.assertEqual(self.journal.get(outcome.run_id).phase, PHASE_ORDERED)

    def test_wait_timeout_probe_pending_keeps_unknown_and_records_wait_fields(self):
        patches = self._patches(
            query_unfinished_ids=MagicMock(side_effect=[{"OLD"}, {"OLD"}]),
            wait_order=MagicMock(side_effect=OrderUncertain("timeout")),
            probe_order_wait_once=MagicMock(return_value=("pending", "waitTime=5")),
        )
        gate = CommitGate(True)
        runner = make_runner(self.journal, gate=gate)
        outcome = self._call(runner, patches)
        self.assertEqual(outcome.kind, OUTCOME_UNCERTAIN)
        self.assertEqual(gate.status, "unknown")
        self.assertEqual(patches["probe_order_wait_once"].call_count, 1)
        self.assertIsNotNone(outcome.wait_order_seconds)
        self.assertEqual(outcome.wait_timeout_seconds, 1.0)

    def test_user_stop_before_confirm_never_calls_confirm(self):
        stop = threading.Event()
        stop.set()
        patches = self._patches()
        gate = CommitGate(True)
        runner = make_runner(self.journal, gate=gate, stop_event=stop)
        outcome = self._call(runner, patches)
        self.assertEqual(outcome.kind, OUTCOME_STOPPED)
        patches["confirm"].assert_not_called()
        self.assertEqual(gate.status, "open")
        self.assertEqual(self.journal.get(outcome.run_id).phase, PHASE_RETRYABLE_FAILED)

    def test_startup_recovery_finds_order_and_never_submits(self):
        target = make_target()
        run_id = self.journal.create_run("测试账号", target.scope_key, MODE_BUY, "G1", "二等座")
        self.journal.update(run_id, PHASE_CONFIRM_SENT, baseline_ids=["OLD"], set_baseline=True)
        self.journal.update(run_id, PHASE_UNKNOWN, error="crashed after confirm")
        gate = CommitGate(True)
        notifier = DummyNotifier()
        runner = make_runner(self.journal, gate=gate, notifier=notifier)
        submit = MagicMock()
        confirm = MagicMock()
        with patch.multiple(
            "engine",
            query_unfinished_ids=MagicMock(return_value={"OLD", "E777"}),
            submit_request=submit,
            confirm=confirm,
        ):
            outcome = runner.run()
        self.assertEqual(outcome.kind, OUTCOME_ORDERED)
        self.assertTrue(outcome.reconciled)
        self.assertEqual(outcome.order_ids, ("E777",))
        self.assertEqual(gate.status, "won")
        submit.assert_not_called()
        confirm.assert_not_called()
        self.assertEqual(self.journal.get(run_id).phase, PHASE_ORDERED)
        self.assertEqual(len(notifier.messages), 1)

    def test_startup_recovery_without_baseline_stays_blocked(self):
        target = make_target()
        run_id = self.journal.create_run("测试账号", target.scope_key, MODE_BUY)
        self.journal.update(run_id, PHASE_UNKNOWN, set_baseline=True, baseline_ids=None)
        gate = CommitGate(True)
        runner = make_runner(self.journal, gate=gate)
        submit = MagicMock()
        with patch.multiple(
            "engine",
            query_unfinished_ids=MagicMock(return_value={"E1"}),
            submit_request=submit,
        ):
            outcome = runner.run()
        self.assertEqual(outcome.kind, OUTCOME_UNCERTAIN)
        self.assertEqual(gate.status, "unknown")
        submit.assert_not_called()

    def test_unresolved_order_for_another_trip_still_blocks_account(self):
        other_run = self.journal.create_run("测试账号", "another-trip-scope", MODE_BUY)
        self.journal.update(
            other_run, PHASE_CONFIRM_SENT, baseline_ids=["OLD"], set_baseline=True
        )
        gate = CommitGate(True)
        runner = make_runner(self.journal, gate=gate)
        submit = MagicMock()
        with patch.multiple(
            "engine",
            query_unfinished_ids=MagicMock(return_value={"OLD", "E_OTHER"}),
            submit_request=submit,
        ):
            outcome = runner.run()
        self.assertEqual(outcome.kind, OUTCOME_ORDERED)
        self.assertTrue(outcome.reconciled)
        self.assertEqual(outcome.order_ids, ("E_OTHER",))
        self.assertEqual(outcome.run_id, other_run)
        self.assertEqual(gate.status, "won")
        submit.assert_not_called()

    def test_two_accounts_never_enter_confirm_concurrently(self):
        gate = CommitGate(True)
        notifier = DummyNotifier()
        state_lock = threading.Lock()
        active = {"now": 0, "max": 0}

        def fake_confirm(*args, **kwargs):
            with state_lock:
                active["now"] += 1
                active["max"] = max(active["max"], active["now"])
            time.sleep(0.06)
            with state_lock:
                active["now"] -= 1
            return True

        def slow_wait(*args, **kwargs):
            time.sleep(0.08)
            return "E1"

        def new_runner(account):
            job = RunnerJob(account, "cookie", make_target(), MODE_BUY)
            return AccountRunner(
                job, RuntimePolicy(poll_interval=3.0, order_wait_timeout=1.0),
                notifier, self.journal, gate, CriticalTracker(),
                threading.Event(),
                session_factory=lambda cookie: SimpleSession(),
            )

        runner_a = new_runner("账号A")
        runner_b = new_runner("账号B")
        patches = self._patches(
            query_unfinished_ids=MagicMock(return_value={"OLD"}),
            confirm=MagicMock(side_effect=fake_confirm),
            wait_order=MagicMock(side_effect=slow_wait),
        )
        barrier = threading.Barrier(3)
        results = []
        results_lock = threading.Lock()

        def worker(runner):
            barrier.wait()
            outcome = runner._execute_order(SimpleSession(), {"train_code": "G1"}, "二等座")
            with results_lock:
                results.append(outcome.kind)

        with patch.multiple("engine", **patches):
            threads = [threading.Thread(target=worker, args=(runner,)) for runner in (runner_a, runner_b)]
            for thread in threads:
                thread.start()
            barrier.wait()
            for thread in threads:
                thread.join(5)
                self.assertFalse(thread.is_alive())

        self.assertEqual(patches["confirm"].call_count, 1)
        self.assertEqual(active["max"], 1)
        self.assertEqual(results.count(OUTCOME_ORDERED), 1)
        self.assertEqual(gate.status, "won")


class PollLoopTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.journal = OrderJournal(os.path.join(self.tmp.name, "orders.db"))
        self.hit = {
            "train_code": "G1", "start_time": "09:00", "can_buy": "Y",
            "secret_str": "x", "from_code": "VNP", "to_code": "AOH",
            "seats": {"二等座": 3},
        }

    def tearDown(self):
        self.tmp.cleanup()

    def _runner(self, mode="buy", max_retry=3, notifier=None):
        target = replace(make_target(), max_retry=max_retry)
        job = RunnerJob("测试账号", "cookie", target, mode)
        return AccountRunner(
            job, RuntimePolicy(poll_interval=0.001, jitter=0.0, hit_notice_interval=30),
            notifier or DummyNotifier(), self.journal, CommitGate(True),
            CriticalTracker(), threading.Event(),
            session_factory=lambda cookie: SimpleSession(),
        )

    def test_watch_deduplicates_hit_and_never_orders(self):
        notifier = DummyNotifier()
        runner = self._runner(MODE_WATCH, max_retry=3, notifier=notifier)
        runner.gate.remove_pending_recovery("recovery:" + runner.job.job_id)
        with patch.multiple(
            "engine",
            discover_query_path=MagicMock(return_value="https://example.invalid/query"),
            query=MagicMock(return_value=([self.hit], "")),
            pick=MagicMock(return_value=(self.hit, "二等座")),
        ):
            outcome = runner._poll_loop(SimpleSession())
        self.assertEqual(outcome.kind, OUTCOME_EXHAUSTED)
        self.assertEqual(len(notifier.messages), 1)
        self.assertEqual(notifier.messages[0][0], "12306 有余票")

    def test_auth_error_stops_immediately(self):
        runner = self._runner("buy", max_retry=3)
        with patch.multiple(
            "engine",
            discover_query_path=MagicMock(return_value="https://example.invalid/query"),
            query=MagicMock(side_effect=AuthExpired("expired")),
        ):
            outcome = runner._poll_loop(SimpleSession())
        self.assertEqual(outcome.kind, OUTCOME_AUTH)

    def test_ordered_outcome_sets_competition_stop(self):
        runner = self._runner("buy", max_retry=3)
        runner._execute_order = MagicMock(return_value=RunOutcome(
            OUTCOME_ORDERED, order_ids=("E123",), run_id=1,
        ))
        with patch.multiple(
            "engine",
            discover_query_path=MagicMock(return_value="https://example.invalid/query"),
            query=MagicMock(return_value=([self.hit], "")),
            pick=MagicMock(return_value=(self.hit, "二等座")),
        ):
            outcome = runner._poll_loop(SimpleSession())
        self.assertEqual(outcome.kind, OUTCOME_ORDERED)
        self.assertTrue(runner.stop_event.is_set())
        runner._execute_order.assert_called_once()


if __name__ == "__main__":
    unittest.main()
