# -*- coding: utf-8 -*-
"""按账号分配不同行程：配置解析、调度分组与桌面端目标构建。"""
from __future__ import annotations

import os
import tempfile
import unittest
from unittest.mock import patch

import yaml

import engine
from app import _build_target, _target_binding_summary, load_ui_preferences, save_ui_preferences
from domain import (
    AccountConfig, MODE_BUY, OUTCOME_ORDERED, RunOutcome, RunnerJob, RuntimePolicy,
    TripTarget,
)
from errors import ConfigError
from main import build_assignment_jobs
from settings import load_config

STATIONS = {"北京南": "VNP", "上海虹桥": "AOH", "北京西": "BXP", "广州南": "IZQ"}


def target_dict(frm="北京南", to="上海虹桥", date="2099-01-02", passenger="张三"):
    return {
        "from_station": frm,
        "to_station": to,
        "train_date": date,
        "trains": ["G1"],
        "seats": ["二等座"],
        "passengers": [passenger],
    }


def snapshot(frm="北京南", to="上海虹桥", passenger="张三", seat="二等座"):
    return {
        "from_station": frm,
        "to_station": to,
        "train_date": "2099-01-02",
        "trains": "G1,G3",
        "exclude_trains": "G5",
        "seats": [seat],
        "depart_from": "00:00",
        "depart_to": "23:59",
        "arrive_from": "00:00",
        "arrive_to": "23:59",
        "time_mode": "exact",
        "depart_enabled": True,
        "arrive_enabled": False,
        "depart_at": "07:00",
        "arrive_at": "08:00",
        "depart_tolerance": 15,
        "arrive_tolerance": 15,
        "selected_passengers": [passenger],
        "passenger_ticket_labels": {passenger: "学生票"},
        "train_types": ["GC"],
        "sort_by": "departure_asc",
        "interval": "4",
        "stop_on_success": True,
        "sale_date": "",
        "sale_time": "",
        "presale_days": 15,
        "sale_lead_seconds": 20,
        "sale_window_seconds": 180,
        "sale_interval": 3.0,
    }


class AssignmentSettingsTest(unittest.TestCase):
    def _load(self, raw):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "config.yaml")
            with open(path, "w", encoding="utf-8") as fh:
                yaml.safe_dump(raw, fh, allow_unicode=True)
            return load_config(path, today=__import__("datetime").date(2026, 1, 1))

    def _base(self):
        return {
            "accounts": [
                {"name": "账号A", "cookie": "cookie-a"},
                {"name": "账号B", "cookie": "cookie-b"},
            ],
            "targets": [],
            "runtime": {"poll_interval": 4.0},
        }

    def test_targets_can_assign_accounts(self):
        raw = self._base()
        first = target_dict()
        first["accounts"] = ["账号A"]
        second = target_dict("北京西", "广州南", passenger="李四")
        second["accounts"] = ["账号B"]
        raw["targets"] = [first, second]
        cfg = self._load(raw)
        self.assertTrue(cfg.has_account_assignments)
        self.assertEqual(cfg.target_accounts, (("账号A",), ("账号B",)))

    def test_legacy_config_without_accounts_stays_sequential_compatible(self):
        raw = self._base()
        raw["targets"] = [target_dict(), target_dict("北京西", "广州南")]
        cfg = self._load(raw)
        self.assertFalse(cfg.has_account_assignments)
        self.assertEqual(cfg.target_accounts, ((), ()))

    def test_partial_assignment_is_rejected(self):
        raw = self._base()
        first = target_dict()
        first["accounts"] = ["账号A"]
        raw["targets"] = [first, target_dict("北京西", "广州南")]
        with self.assertRaises(ConfigError) as ctx:
            self._load(raw)
        self.assertIn("也需要填写 accounts", str(ctx.exception))

    def test_same_account_in_two_targets_is_rejected(self):
        raw = self._base()
        first = target_dict()
        first["accounts"] = ["账号A"]
        second = target_dict("北京西", "广州南")
        second["accounts"] = ["账号A", "账号B"]
        raw["targets"] = [first, second]
        with self.assertRaises(ConfigError) as ctx:
            self._load(raw)
        self.assertIn("每个账号只能有一个任务", str(ctx.exception))

    def test_same_target_can_be_shared_by_multiple_accounts(self):
        raw = self._base()
        first = target_dict()
        first["accounts"] = ["账号A", "账号B"]
        raw["targets"] = [first]
        cfg = self._load(raw)
        self.assertEqual(cfg.target_accounts, (("账号A", "账号B"),))


class AssignmentJobsTest(unittest.TestCase):
    def _config(self):
        raw = {
            "accounts": [],
            "targets": [
                dict(target_dict(), accounts=["账号A"]),
                dict(target_dict("北京西", "广州南", passenger="李四"), accounts=["账号B"]),
            ],
            "runtime": {"poll_interval": 4.0},
        }
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "config.yaml")
            with open(path, "w", encoding="utf-8") as fh:
                yaml.safe_dump(raw, fh, allow_unicode=True)
            return load_config(path, today=__import__("datetime").date(2026, 1, 1))

    def test_builds_one_job_per_assigned_account_with_resolved_station_codes(self):
        cfg = self._config()
        accounts = [AccountConfig("账号A", "cookie-a"), AccountConfig("账号B", "cookie-b")]
        jobs = build_assignment_jobs(cfg, accounts, STATIONS, MODE_BUY)
        self.assertEqual([job.account_name for job in jobs], ["账号A", "账号B"])
        self.assertEqual(jobs[0].target.from_code, "VNP")
        self.assertEqual(jobs[0].target.to_code, "AOH")
        self.assertEqual(jobs[1].target.from_code, "BXP")
        self.assertEqual(jobs[1].target.to_code, "IZQ")
        self.assertNotEqual(jobs[0].target, jobs[1].target)

    def test_selected_account_filter_keeps_only_its_job(self):
        cfg = self._config()
        accounts = [AccountConfig("账号B", "cookie-b")]
        jobs = build_assignment_jobs(cfg, accounts, STATIONS, MODE_BUY, selected=["账号B"])
        self.assertEqual([job.account_name for job in jobs], ["账号B"])

    def test_unknown_account_reference_is_rejected(self):
        raw = {
            "accounts": [],
            "targets": [dict(target_dict(), accounts=["缺失账号"])],
            "runtime": {"poll_interval": 4.0},
        }
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "config.yaml")
            with open(path, "w", encoding="utf-8") as fh:
                yaml.safe_dump(raw, fh, allow_unicode=True)
            cfg = load_config(path, today=__import__("datetime").date(2026, 1, 1))
        with self.assertRaises(ConfigError) as ctx:
            build_assignment_jobs(cfg, [AccountConfig("账号A", "cookie-a")], STATIONS, MODE_BUY)
        self.assertIn("缺失账号", str(ctx.exception))


class TaskCoordinatorTest(unittest.TestCase):
    def setUp(self):
        self.target_a = TripTarget("北京南", "上海虹桥", "VNP", "AOH", "2099-01-02", passengers=("张三",))
        self.target_b = TripTarget("北京西", "广州南", "BXP", "IZQ", "2099-01-02", passengers=("李四",))

    def test_groups_by_target_and_keeps_accounts_unique(self):
        jobs = [
            RunnerJob("账号A", "cookie-a", self.target_a, MODE_BUY),
            RunnerJob("账号B", "cookie-b", self.target_a, MODE_BUY),
            RunnerJob("账号C", "cookie-c", self.target_b, MODE_BUY),
        ]
        groups = engine.group_jobs_by_target(jobs)
        self.assertEqual([[job.account_name for job in group] for group in groups], [
            ["账号A", "账号B"], ["账号C"],
        ])
        with self.assertRaises(ValueError):
            engine.group_jobs_by_target([
                RunnerJob("账号A", "cookie-a", self.target_a, MODE_BUY),
                RunnerJob("账号A", "cookie-a", self.target_b, MODE_BUY),
            ])

    def test_separate_target_groups_get_separate_competitions_and_results(self):
        created = []

        class FakeCompetition:
            def __init__(self, jobs, policy, notifier, journal, *, stop_on_success=True,
                         global_gate=None, on_result=None, on_status=None, on_complete=None,
                         session_factory=None):
                self.jobs = list(jobs)
                self.stop_on_success = stop_on_success
                self.global_gate = global_gate
                self.on_result = on_result
                self.on_status = on_status
                self.stopped = False
                self.stopped_jobs = set()
                self.alive = False
                self.critical = False
                created.append(self)

            def start(self):
                self.alive = True

            def stop(self):
                self.stopped = True

            def stop_job(self, job_id):
                if any(job.job_id == job_id for job in self.jobs):
                    self.stopped_jobs.add(job_id)
                    return True
                return False

            def is_alive(self):
                return self.alive

            def in_critical_section(self):
                return self.critical

        jobs = [
            RunnerJob("账号A", "cookie-a", self.target_a, MODE_BUY),
            RunnerJob("账号B", "cookie-b", self.target_a, MODE_BUY),
            RunnerJob("账号C", "cookie-c", self.target_b, MODE_BUY),
        ]
        seen = []
        with patch("engine.Competition", FakeCompetition):
            coordinator = engine.TaskCoordinator(
                jobs, RuntimePolicy(), notifier=object(), journal=object(),
                stop_on_success=True, on_result=lambda job, outcome: seen.append(job.account_name),
            )
        self.assertEqual(coordinator.target_count, 2)
        self.assertEqual([len(group.jobs) for group in created], [2, 1])
        self.assertTrue(all(group.stop_on_success for group in created))

        coordinator.start()
        self.assertTrue(all(group.alive for group in created))
        created[0].critical = True
        self.assertTrue(coordinator.in_critical_section())
        created[0].critical = False
        self.assertFalse(coordinator.in_critical_section())

        for index, group in enumerate(created):
            for job in group.jobs:
                group.alive = False
                group.on_result(job, RunOutcome(OUTCOME_ORDERED, order_ids=("E%d" % index,)))
        outcomes = coordinator.wait()
        self.assertEqual(len(outcomes), 3)
        self.assertEqual(sorted(seen), ["账号A", "账号B", "账号C"])
        self.assertEqual(
            [pair[0].account_name for pair in coordinator.result_pairs()],
            ["账号A", "账号B", "账号C"],
        )

        coordinator.stop()
        self.assertTrue(all(group.stopped for group in created))
        self.assertTrue(coordinator.stop_job(jobs[0].job_id))
        self.assertIn(jobs[0].job_id, created[0].stopped_jobs)


class DesktopSnapshotTest(unittest.TestCase):
    def test_snapshot_builds_independent_targets_per_account(self):
        first, interval = _build_target(snapshot(), STATIONS, MODE_BUY)
        second, _ = _build_target(
            snapshot("北京西", "广州南", passenger="李四", seat="一等座"), STATIONS, MODE_BUY
        )
        self.assertEqual(interval, 4.0)
        self.assertEqual(first.seats, ("二等座",))
        self.assertEqual(first.passenger_ticket_types, (("张三", "3"),))
        self.assertEqual((first.depart_from, first.depart_to), ("06:45", "07:15"))
        self.assertEqual((first.arrive_from, first.arrive_to), ("00:00", "23:59"))
        self.assertEqual(second.seats, ("一等座",))
        self.assertEqual(second.passengers, ("李四",))
        self.assertNotEqual(first.key, second.key)

    def test_snapshot_binding_roundtrips_in_ui_preferences(self):
        prefs = {"account_targets": {"账号A": snapshot()}}
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "ui_preferences.json")
            save_ui_preferences(prefs, path)
            loaded = load_ui_preferences(path)
        self.assertIn("账号A", loaded["account_targets"])
        self.assertEqual(loaded["account_targets"]["账号A"]["from_station"], "北京南")
        self.assertEqual(loaded["account_targets"]["账号A"]["selected_passengers"], ["张三"])
        self.assertIn("北京南→上海虹桥", _target_binding_summary(loaded["account_targets"]["账号A"]))


if __name__ == "__main__":
    unittest.main()
