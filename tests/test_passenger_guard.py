# -*- coding: utf-8 -*-
"""同行人防重复购票护栏：时段解析、启动前冲突检测、运行期闸门与引擎接线。"""
from __future__ import annotations

import datetime
import threading
import time
import unittest
from dataclasses import replace
from unittest.mock import MagicMock, patch

from domain import (
    MODE_BUY, MODE_OBSERVE, MODE_SALE, MODE_WATCH, OUTCOME_EXHAUSTED, OUTCOME_ORDERED,
    OUTCOME_RETRYABLE, OUTCOME_STOPPED, OUTCOME_UNCERTAIN, RunOutcome, RunnerJob,
    RuntimePolicy, TripTarget,
)
from engine import AccountRunner, CommitGate, CriticalTracker, TaskCoordinator
from passenger_guard import (
    PassengerConflictGuard, find_conflicting_jobs, find_startup_conflicts, journey_interval,
    target_window_interval,
)


DATE = "2027-01-07"
DAY = datetime.date.fromisoformat(DATE).toordinal()


def make_target(**overrides):
    data = dict(
        from_station="张家界", to_station="长沙", from_code="DYQ", to_code="CSQ",
        train_date=DATE, trains=("T3647",), seats=("一等座",), passengers=("张三",),
        depart_from="06:00", depart_to="12:00",
        arrive_from="08:00", arrive_to="14:00",
    )
    data.update(overrides)
    return TripTarget(**data)


def make_hit(train_code="T3647", start="09:00", arrive="11:00", duration="02:00"):
    return {
        "train_code": train_code, "start_time": start, "arrive_time": arrive,
        "duration": duration, "seats": {"一等座": 5, "二等座": 5}, "can_buy": "Y",
        "from_code": "DYQ", "to_code": "CSQ",
    }


class JourneyIntervalTest(unittest.TestCase):
    def test_same_day_interval_uses_start_and_duration(self):
        interval = journey_interval(DATE, "07:39", "10:57", "03:18")
        self.assertEqual(interval, (DAY * 1440 + 7 * 60 + 39, DAY * 1440 + 10 * 60 + 57))

    def test_overnight_uses_duration_or_arrive_rollover(self):
        with_duration = journey_interval(DATE, "23:00", "01:00", "02:00")
        self.assertEqual(with_duration[1] - with_duration[0], 120)
        without_duration = journey_interval(DATE, "23:00", "01:00", "")
        self.assertEqual(without_duration[1] - without_duration[0], 120)
        self.assertEqual(without_duration, with_duration)

    def test_invalid_values_return_none(self):
        self.assertIsNone(journey_interval("", "09:00", "11:00", "02:00"))
        self.assertIsNone(journey_interval(DATE, "", "11:00", "02:00"))
        self.assertIsNone(journey_interval(DATE, "09:00", "", ""))

    def test_target_window_morning_and_evening_are_disjoint(self):
        morning = make_target(
            depart_from="06:00", depart_to="09:00", arrive_from="08:00", arrive_to="12:00",
        )
        evening = make_target(
            depart_from="18:00", depart_to="22:00", arrive_from="20:00", arrive_to="23:59",
        )
        first = target_window_interval(morning)
        second = target_window_interval(evening)
        self.assertLessEqual(first[1], second[0])


class StartupConflictsTest(unittest.TestCase):
    def test_same_passenger_same_day_overlapping_targets_flagged(self):
        first = RunnerJob("账号A", "c", make_target(
            trains=("G1",), depart_from="06:00", depart_to="10:00",
            arrive_from="08:00", arrive_to="13:00",
        ), MODE_BUY)
        second = RunnerJob("账号B", "c", make_target(
            from_station="长沙", to_station="广州", from_code="CSQ", to_code="IZQ",
            trains=("G2",), depart_from="09:00", depart_to="14:00",
            arrive_from="11:00", arrive_to="18:00",
        ), MODE_BUY)
        conflicts = find_startup_conflicts([first, second])
        self.assertEqual(len(conflicts), 1)
        item = conflicts[0]
        self.assertEqual(item["passengers"], ["张三"])
        self.assertEqual(item["date"], DATE)
        self.assertEqual(item["shared_trains"], [])
        self.assertTrue(item["time_overlap"])

    def test_disjoint_time_windows_are_not_flagged(self):
        first = RunnerJob("账号A", "c", make_target(
            trains=("G1",), depart_from="06:00", depart_to="09:00",
            arrive_from="08:00", arrive_to="12:00",
        ), MODE_BUY)
        second = RunnerJob("账号B", "c", make_target(
            from_station="长沙", to_station="广州", from_code="CSQ", to_code="IZQ",
            trains=("G2",), depart_from="18:00", depart_to="22:00",
            arrive_from="20:00", arrive_to="23:59",
        ), MODE_BUY)
        self.assertEqual(find_startup_conflicts([first, second]), [])

    def test_shared_explicit_train_is_flagged(self):
        first = RunnerJob("账号A", "c", make_target(
            trains=("T3647",), depart_from="06:00", depart_to="09:00",
            arrive_from="08:00", arrive_to="10:00",
        ), MODE_BUY)
        second = RunnerJob("账号B", "c", make_target(
            trains=("t3647",), seats=("二等座",),
            depart_from="18:00", depart_to="22:00", arrive_from="20:00", arrive_to="23:59",
        ), MODE_BUY)
        conflicts = find_startup_conflicts([first, second])
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0]["shared_trains"], ["T3647"])

    def test_different_date_passenger_or_readonly_mode_not_flagged(self):
        base = RunnerJob("账号A", "c", make_target(), MODE_BUY)
        tomorrow = RunnerJob("账号B", "c", replace(make_target(), train_date="2027-01-08"), MODE_BUY)
        other_person = RunnerJob("账号B", "c", replace(make_target(), passengers=("李四",)), MODE_BUY)
        watch = RunnerJob("账号B", "c", make_target(), MODE_WATCH)
        observe = RunnerJob("账号B", "c", make_target(), MODE_OBSERVE)
        self.assertEqual(find_startup_conflicts([base, tomorrow]), [])
        self.assertEqual(find_startup_conflicts([base, other_person]), [])
        self.assertEqual(find_startup_conflicts([base, watch]), [])
        self.assertEqual(find_startup_conflicts([base, observe]), [])

    def test_identical_target_multi_account_left_to_group_gate(self):
        first = RunnerJob("账号A", "c", make_target(), MODE_BUY)
        second = RunnerJob("账号B", "c", make_target(), MODE_BUY)
        self.assertEqual(find_startup_conflicts([first, second]), [])


class ConflictingJobsAfterSuccessTest(unittest.TestCase):
    def _jobs(self):
        source = RunnerJob("账号A", "c", make_target(
            depart_from="08:00", depart_to="09:00", arrive_from="10:00", arrive_to="11:00",
        ), MODE_BUY)
        overlap = RunnerJob("账号B", "c", make_target(
            from_station="长沙", to_station="广州", from_code="CSQ", to_code="IZQ",
            trains=("G2",), depart_from="10:00", depart_to="16:00",
            arrive_from="12:00", arrive_to="18:00",
        ), MODE_BUY)
        evening = RunnerJob("账号C", "c", make_target(
            trains=("G3",), depart_from="18:00", depart_to="22:00",
            arrive_from="20:00", arrive_to="23:59",
        ), MODE_SALE)
        other_day = RunnerJob("账号D", "c", replace(
            make_target(), train_date="2027-01-08", depart_from="08:00", depart_to="12:00",
        ), MODE_BUY)
        other_person = RunnerJob("账号E", "c", replace(
            make_target(), passengers=("李四",),
        ), MODE_BUY)
        watch = RunnerJob("账号F", "c", make_target(), MODE_WATCH)
        return source, [source, overlap, evening, other_day, other_person, watch]

    def test_ordered_outcome_stops_only_overlapping_order_capable_jobs(self):
        source, jobs = self._jobs()
        outcome = RunOutcome(
            OUTCOME_ORDERED, order_ids=("E1",), travel_date=DATE,
            depart_time="09:00", arrive_time="11:00", duration="02:00",
            train_code="G1",
        )
        conflicting = find_conflicting_jobs(jobs, source, outcome)
        self.assertEqual([job.account_name for job in conflicting], ["账号B"])

    def test_uncertain_outcome_also_stops_conflicting_jobs(self):
        source, jobs = self._jobs()
        outcome = RunOutcome(
            OUTCOME_UNCERTAIN, travel_date=DATE, depart_time="09:00",
            arrive_time="11:00", duration="02:00",
        )
        self.assertEqual(
            [job.account_name for job in find_conflicting_jobs(jobs, source, outcome)],
            ["账号B"],
        )

    def test_missing_interval_falls_back_to_same_date_conservatively(self):
        source, jobs = self._jobs()
        outcome = RunOutcome(OUTCOME_ORDERED, order_ids=("E1",))
        names = [job.account_name for job in find_conflicting_jobs(jobs, source, outcome)]
        self.assertIn("账号B", names)
        self.assertIn("账号C", names)
        self.assertNotIn("账号D", names)  # 不同日期不拦
        self.assertNotIn("账号E", names)
        self.assertNotIn("账号F", names)


class PassengerConflictGuardTest(unittest.TestCase):
    def test_committing_overlap_is_busy_and_release_unlocks(self):
        guard = PassengerConflictGuard()
        self.assertEqual(guard.claim("账号A", ("张三",), DATE, make_hit("G1"))[0], "ok")
        verdict, detail = guard.claim(
            "账号B", ("张三",), DATE, make_hit("G2", "10:00", "12:00", "02:00"),
        )
        self.assertEqual(verdict, "busy")
        self.assertIn("账号A", detail)
        self.assertIn("张三", detail)
        self.assertTrue(guard.release("账号A"))
        self.assertIsNone(guard.state_of("账号A"))
        self.assertEqual(guard.claim(
            "账号B", ("张三",), DATE, make_hit("G2", "10:00", "12:00", "02:00"),
        )[0], "ok")

    def test_ordered_blocks_overlap_but_allows_non_overlap_or_other_person_or_date(self):
        guard = PassengerConflictGuard()
        guard.claim("账号A", ("张三",), DATE, make_hit("G1", "09:00", "11:00", "02:00"))
        self.assertTrue(guard.mark_ordered("账号A"))
        self.assertEqual(guard.state_of("账号A"), "ordered")
        verdict, detail = guard.claim(
            "账号B", ("张三",), DATE, make_hit("G2", "10:00", "12:00", "02:00"),
        )
        self.assertEqual(verdict, "blocked")
        self.assertIn("成功购票", detail)
        self.assertIn("账号A", detail)
        # 同一乘车人同日但时段不重叠（如当天第二段行程）允许。
        self.assertEqual(guard.claim(
            "账号B", ("张三",), DATE, make_hit("G3", "18:00", "20:00", "02:00"),
        )[0], "ok")
        # 不同乘车人/不同日期允许（不同日期同一钟点不冲突）。
        self.assertEqual(guard.claim(
            "账号C", ("李四",), DATE, make_hit("G4", "10:00", "12:00", "02:00"),
        )[0], "ok")
        self.assertEqual(guard.claim(
            "账号D", ("张三",), "2027-01-08", make_hit("G5", "10:00", "12:00", "02:00"),
        )[0], "ok")
        # 同一账号已有成功订单后再次 claim 被拦。
        self.assertEqual(guard.claim(
            "账号A", ("张三",), DATE, make_hit("G1", "09:00", "11:00", "02:00"),
        )[0], "blocked")

    def test_unknown_blocks_overlapping_jobs(self):
        guard = PassengerConflictGuard()
        guard.claim("账号A", ("张三",), DATE, make_hit("G1"))
        self.assertTrue(guard.mark_unknown("账号A"))
        verdict, detail = guard.claim(
            "账号B", ("张三",), DATE, make_hit("G2", "10:00", "12:00", "02:00"),
        )
        self.assertEqual(verdict, "blocked")
        self.assertIn("待核对", detail)

    def test_cross_midnight_overlap_is_detected_across_dates(self):
        guard = PassengerConflictGuard()
        guard.claim("账号A", ("张三",), DATE, make_hit("K1", "23:00", "02:00", "03:00"))
        self.assertTrue(guard.mark_ordered("账号A"))
        # 次日 01:00 出发的红眼车与前一天 23:00 出发的跨夜车重叠。
        verdict, _ = guard.claim(
            "账号B", ("张三",), "2027-01-08", make_hit("K2", "01:00", "05:00", "04:00"),
        )
        self.assertEqual(verdict, "blocked")
        # 次日早上 08:00 出发不重叠。
        self.assertEqual(guard.claim(
            "账号B", ("张三",), "2027-01-08", make_hit("K3", "08:00", "10:00", "02:00"),
        )[0], "ok")

    def test_remember_existing_is_conservative_same_date(self):
        guard = PassengerConflictGuard()
        guard.remember_existing("账号A", ("张三",), DATE, state="ordered")
        self.assertEqual(guard.claim(
            "账号B", ("张三",), DATE, make_hit("G1", "01:00", "02:00", "01:00"),
        )[0], "blocked")
        self.assertEqual(guard.claim(
            "账号B", ("张三",), "2027-01-08", make_hit("G2", "01:00", "02:00", "01:00"),
        )[0], "ok")


class EngineGuardWiringTest(unittest.TestCase):
    def _runner(self, account, target, guard, max_retry=1):
        job = RunnerJob(account, "cookie", replace(target, max_retry=max_retry), MODE_BUY)
        return AccountRunner(
            job, RuntimePolicy(poll_interval=0.001, jitter=0.0, hit_notice_interval=30),
            MagicMock(), MagicMock(), CommitGate(True), CriticalTracker(), threading.Event(),
            session_factory=lambda cookie: object(),
            conflict_guard=guard,
            telemetry=False,
        )

    def _poll(self, runner, hit):
        with patch.multiple(
            "engine",
            discover_query_path=MagicMock(return_value="https://example.invalid/query"),
            query=MagicMock(return_value=([hit], "")),
            pick=MagicMock(return_value=(hit, "一等座")),
        ):
            return runner._poll_loop(object())

    def test_poll_loop_blocks_after_other_account_ordered(self):
        guard = PassengerConflictGuard()
        self.assertEqual(guard.claim("账号A", ("张三",), DATE, make_hit("G1"))[0], "ok")
        guard.mark_ordered("账号A")
        runner = self._runner("账号B", make_target(), guard)
        runner._execute_order = MagicMock()
        outcome = self._poll(runner, make_hit("G2", "10:00", "12:00", "02:00"))
        self.assertEqual(outcome.kind, OUTCOME_STOPPED)
        self.assertIn("成功购票", outcome.message)
        runner._execute_order.assert_not_called()

    def test_poll_loop_busy_does_not_call_execute_order(self):
        guard = PassengerConflictGuard()
        guard.claim("账号A", ("张三",), DATE, make_hit("G1"))
        runner = self._runner("账号B", make_target(), guard)
        runner._execute_order = MagicMock()
        outcome = self._poll(runner, make_hit("G2", "10:00", "12:00", "02:00"))
        self.assertNotEqual(outcome.kind, OUTCOME_ORDERED)
        runner._execute_order.assert_not_called()

    def test_poll_loop_retryable_releases_claim(self):
        guard = PassengerConflictGuard()
        runner = self._runner("账号A", make_target(), guard)
        runner._execute_order = MagicMock(return_value=RunOutcome(OUTCOME_RETRYABLE, message="no"))
        self._poll(runner, make_hit("G1"))
        self.assertIsNone(guard.state_of("账号A"))
        self.assertEqual(guard.claim(
            "账号B", ("张三",), DATE, make_hit("G2", "10:00", "12:00", "02:00"),
        )[0], "ok")

    def test_poll_loop_switches_to_next_priority_train_after_queue_rejection(self):
        """第一优先车次被 12306 以排队超余票拒绝后，下一轮应换到第二优先车次。"""
        guard = PassengerConflictGuard()
        target = make_target(trains=("T3591", "T6291", "T8429"), seats=("二等座",))
        runner = self._runner("账号A", target, guard, max_retry=2)
        attempted = []

        def fake_order(sess, hit, seat, route=None):
            attempted.append((hit["train_code"], seat))
            return RunOutcome(
                OUTCOME_RETRYABLE,
                message="确认占座未成立: 排队人数现已超过余票数，请您选择其他席别或车次。",
            )

        runner._execute_order = MagicMock(side_effect=fake_order)
        hits = []
        for code in ("T3591", "T6291", "T8429"):
            hit = make_hit(code)
            hit["secret_str"] = "secret-" + code
            hits.append(hit)
        with patch.multiple(
            "engine",
            discover_query_path=MagicMock(return_value="https://example.invalid/query"),
            query=MagicMock(return_value=(hits, "")),
        ):
            runner._poll_loop(object())
        self.assertEqual(attempted, [("T3591", "二等座"), ("T6291", "二等座")])

    def test_train_capacity_cooldown_escalates_and_resets(self):
        runner = self._runner("账号A", make_target(trains=("T3647",)), PassengerConflictGuard())
        hit = make_hit("T3647")
        rejected = RunOutcome(
            OUTCOME_RETRYABLE,
            message="排队人数现已超过余票数，请选择其他席别或车次",
        )
        with patch("engine.time.monotonic", return_value=1000.0):
            for expected in (1002.5, 1005.0, 1010.0, 1015.0):
                self.assertTrue(runner._note_train_capacity_rejection(hit, rejected))
                self.assertAlmostEqual(runner._train_cooldowns["T3647"], expected)
        with patch("engine.time.monotonic", return_value=1070.0):
            self.assertTrue(runner._note_train_capacity_rejection(hit, rejected))
            self.assertAlmostEqual(runner._train_cooldowns["T3647"], 1072.5)

    def test_order_rejection_classes_choose_backoff_terminal_or_retry(self):
        runner = self._runner("账号A", make_target(), PassengerConflictGuard())
        hit = make_hit("T3647")
        action, detail = runner._handle_order_retryable_rejection(
            hit, RunOutcome(OUTCOME_RETRYABLE, message="操作过于频繁，请稍后再试"), failures=0,
        )
        self.assertEqual(action, "backoff")
        self.assertGreater(detail, 0)
        action, detail = runner._handle_order_retryable_rejection(
            hit,
            RunOutcome(OUTCOME_RETRYABLE, message="所选乘车人与账号联系人不匹配，缺少 1 项"),
            failures=0,
        )
        self.assertEqual(action, "terminal")
        self.assertIn("乘车人", detail)
        action, detail = runner._handle_order_retryable_rejection(
            hit, RunOutcome(OUTCOME_RETRYABLE, message="下单链路超过时间预算（提交订单前）"),
            failures=0,
        )
        self.assertEqual(action, "retry")
        self.assertEqual(detail, "")

    def test_poll_loop_stops_on_terminal_business_rejection(self):
        runner = self._runner("账号A", make_target(), PassengerConflictGuard(), max_retry=3)
        runner._execute_order = MagicMock(return_value=RunOutcome(
            OUTCOME_RETRYABLE, run_id=3,
            message="所选乘车人与账号联系人不匹配，缺少 1 项",
        ))
        outcome = self._poll(runner, make_hit("T3647"))
        self.assertEqual(outcome.kind, OUTCOME_STOPPED)
        self.assertEqual(outcome.run_id, 3)
        self.assertIn("乘车人", outcome.message)
        self.assertEqual(runner._execute_order.call_count, 1)

    def test_poll_loop_turbo_risk_rejection_backs_off_and_skips_further_submit(self):
        job = RunnerJob("账号A", "cookie", replace(make_target(), max_retry=3), MODE_SALE)
        runner = AccountRunner(
            job,
            RuntimePolicy(
                poll_interval=0.001, jitter=0.0, hit_notice_interval=30,
                turbo_sale=True, sale_interval=0.3,
            ),
            MagicMock(), MagicMock(), CommitGate(True), CriticalTracker(), threading.Event(),
            session_factory=lambda cookie: object(),
            conflict_guard=PassengerConflictGuard(),
            telemetry=False,
        )
        runner._execute_order = MagicMock(return_value=RunOutcome(
            OUTCOME_RETRYABLE, run_id=4, message="操作过于频繁，请稍后再试",
        ))
        outcome = self._poll(runner, make_hit("T3647"))
        self.assertEqual(outcome.kind, OUTCOME_EXHAUSTED)
        self.assertEqual(runner._execute_order.call_count, 1)
        self.assertGreater(runner._risk_cooldown_until, time.monotonic())

    def test_poll_loop_status_mentions_cooling_train_and_priority_switch(self):
        statuses = []
        target = make_target(trains=("T3591", "T6291"), seats=("二等座",))
        runner = self._runner("账号A", target, PassengerConflictGuard(), max_retry=2)
        runner.on_status = lambda job, state, detail: statuses.append((state, detail))
        runner._execute_order = MagicMock(return_value=RunOutcome(
            OUTCOME_RETRYABLE,
            message="确认占座未成立: 排队人数现已超过余票数，请选择其他席别或车次。",
        ))
        hits = []
        for code in ("T3591", "T6291"):
            hit = make_hit(code)
            hit["secret_str"] = "secret-" + code
            hits.append(hit)
        with patch.multiple(
            "engine",
            discover_query_path=MagicMock(return_value="https://example.invalid/query"),
            query=MagicMock(return_value=(hits, "")),
        ):
            runner._poll_loop(object())
        self.assertTrue(any(
            "T3591 冷却中，优先尝试其他候选车次" in detail for _state, detail in statuses
        ))

    def test_poll_loop_success_keeps_ordered_claim(self):
        guard = PassengerConflictGuard()
        runner = self._runner("账号A", make_target(), guard)
        runner._execute_order = MagicMock(return_value=RunOutcome(
            OUTCOME_ORDERED, order_ids=("E1",), travel_date=DATE,
            depart_time="09:00", arrive_time="11:00", duration="02:00",
            train_code="G1",
        ))
        outcome = self._poll(runner, make_hit("G1"))
        self.assertEqual(outcome.kind, OUTCOME_ORDERED)
        self.assertEqual(guard.state_of("账号A"), "ordered")
        self.assertTrue(runner.stop_event.is_set())
        self.assertEqual(guard.claim(
            "账号B", ("张三",), DATE, make_hit("G2", "10:00", "12:00", "02:00"),
        )[0], "blocked")

    def test_task_coordinator_injects_shared_guard_into_all_competitions(self):
        created = []

        class FakeCompetition:
            def __init__(self, jobs, policy, notifier, journal, **kwargs):
                self.jobs = list(jobs)
                created.append(self)

        first = RunnerJob("账号A", "c", make_target(), MODE_BUY)
        second = RunnerJob("账号B", "c", make_target(
            from_station="长沙", to_station="广州", from_code="CSQ", to_code="IZQ",
        ), MODE_BUY)
        with patch("engine.Competition", FakeCompetition):
            coordinator = TaskCoordinator([first, second], RuntimePolicy(), object(), object())
        self.assertIsInstance(coordinator.conflict_guard, PassengerConflictGuard)
        self.assertEqual(len(created), 2)
        self.assertTrue(all(
            getattr(item, "conflict_guard", None) is coordinator.conflict_guard
            for item in created
        ))


if __name__ == "__main__":
    unittest.main()
