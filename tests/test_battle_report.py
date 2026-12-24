# -*- coding: utf-8 -*-
"""本轮战报 + 一键放宽建议回归。"""
from __future__ import annotations

import tkinter as tk
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock

from battle_report import build_battle_report, suggest_relaxations
from domain import (
    MODE_SALE, MODE_WATCH, OUTCOME_ORDERED, OUTCOME_STOPPED, RunnerJob, RunOutcome, TripTarget,
)


def make_target(**overrides):
    data = dict(
        from_station="张家界", to_station="长沙", from_code="DYQ", to_code="CSQ",
        train_date="2027-01-07", trains=("T3647",), seats=("一等座",), passengers=("张三",),
    )
    data.update(overrides)
    return TripTarget(**data)


def t3647_record(**overrides):
    record = {
        "mode": "sale", "sale_at": "2027-01-07 16:30:00",
        "poll": {
            "rounds": 120, "queries": 120, "rate_limited": 0, "auth_failures": 0,
            "other_errors": 0, "challenges": 0,
            "session": {
                "total": 322, "errors": 0, "status_200": 322, "status_401": 0,
                "status_403": 0, "status_429": 0, "status_5xx": 0, "status_other": 0,
                "rtt_avg_ms": 120.0, "rtt_p95_ms": 250.0,
            },
        },
        "boundary_burst": {"enabled": True, "probes_started": 40, "errors": 0, "hit": False},
        "precise_clock_records": 0,
        "session_requests": 322, "extra_probe_requests": 40, "total_requests": 362,
        "last_eligible": 0, "last_waitlist": 1, "last_removed": {"seat_or_inventory": 1},
        "order": {"would_hit": False}, "risk_events": 0,
    }
    record.update(overrides)
    return record


class T3647ReportTest(unittest.TestCase):
    def setUp(self):
        self.job = RunnerJob("账号A", "cookie", make_target(), MODE_SALE)

    def test_waitlist_only_healthy_network_explains_not_a_program_fault(self):
        outcome = RunOutcome(
            OUTCOME_STOPPED, message="已停止", battle_report=t3647_record(),
        )
        summary = build_battle_report([(self.job, outcome)], stop_requested=True)
        self.assertIn("T3647", summary["title"])
        self.assertIn("首波无一等座直接库存", summary["title"])
        self.assertIn("只返回候补", summary["title"])
        self.assertIn("不是程序故障", summary["title"])
        text = "\n".join(summary["lines"])
        self.assertIn("直接可购 0 个、候补候选 1 个", text)
        self.assertIn("最后一轮被筛掉：席别/余票不足 1 个", text)
        self.assertIn("HTTP 200 322 次", text)
        self.assertIn("401 0", text)
        self.assertIn("429 0", text)
        self.assertIn("没有发现 401/403/429/5xx、限流或网络错误", text)
        self.assertIn("开售边界探测：发出 40 次、错误 0 次、未命中", text)
        self.assertEqual(
            summary["buttons"], ["继续蹲守", "放宽条件重查", "打开官方候补页"],
        )
        self.assertTrue(summary["can_retry"])
        actions = "\n".join(summary["actions"])
        self.assertIn("官方候补", actions)
        self.assertIn("继续蹲守", actions)
        self.assertIn("放宽条件重查", actions)

    def test_http_abnormal_report_does_not_blame_only_inventory(self):
        record = t3647_record()
        record["poll"]["session"].update({
            "status_200": 100, "status_429": 2, "errors": 1,
        })
        record["poll"].update({"rate_limited": 2, "other_errors": 1})
        record["risk_events"] = 3
        outcome = RunOutcome(OUTCOME_STOPPED, message="已停止", battle_report=record)
        summary = build_battle_report([(self.job, outcome)])
        text = "\n".join(summary["lines"])
        self.assertIn("网络/接口异常", summary["title"])
        self.assertIn("发现异常", text)
        self.assertIn("429 限流 2 次", text)
        self.assertIn("网络错误 1 次", text)
        self.assertTrue(summary["can_retry"])

    def test_ordered_result_has_no_retry_buttons(self):
        outcome = RunOutcome(OUTCOME_ORDERED, order_ids=("E123",), run_id=1)
        summary = build_battle_report([(self.job, outcome)])
        self.assertEqual(summary["title"], "本轮已抢到票")
        self.assertFalse(summary["can_retry"])
        self.assertEqual(summary["buttons"], [])
        self.assertIn("E123", "\n".join(summary["lines"]))

    def test_missing_telemetry_falls_back_gracefully(self):
        outcome = RunOutcome(OUTCOME_STOPPED, message="已停止")
        summary = build_battle_report([(self.job, outcome)], stop_requested=True)
        text = "\n".join(summary["lines"])
        self.assertIn("没有可用的遥测摘要", text)
        self.assertTrue(summary["can_retry"])
        self.assertEqual(len(summary["buttons"]), 3)


class RelaxSuggestionTest(unittest.TestCase):
    def test_suggestions_prioritize_removed_reasons(self):
        target = make_target(
            depart_from="06:00", depart_to="09:00", arrive_from="08:00", arrive_to="12:00",
        )
        report = {"last_removed": {
            "seat_or_inventory": 1, "not_whitelisted": 1, "depart_time": 1,
        }}
        suggestions = suggest_relaxations(target, report)
        keys = [item["key"] for item in suggestions]
        self.assertEqual(keys[0], "add_seats")
        self.assertIn("clear_trains", keys)
        self.assertIn("clear_time_windows", keys)
        self.assertTrue(any("T3647" in item["label"] for item in suggestions))
        self.assertTrue(any("补充" in item["label"] for item in suggestions))

    def test_already_widest_target_has_no_suggestion(self):
        target = make_target(
            trains=(), seats=tuple(__import__("domain").SEAT_CHOICES),
        )
        self.assertEqual(suggest_relaxations(target, None), [])


class ResultCardDialogTest(unittest.TestCase):
    def test_dialog_shows_three_action_buttons_and_calls_app(self):
        try:
            root = tk.Tk()
        except Exception:
            self.skipTest("Tk display not available")
        root.withdraw()

        job = RunnerJob("账号A", "cookie", make_target(), MODE_SALE)
        outcome = RunOutcome(
            OUTCOME_STOPPED, message="已停止", battle_report=t3647_record(),
        )
        calls = []
        root._show_page = lambda key: calls.append(("show_page", key))
        root.continue_watch = lambda minutes: calls.append(("continue_watch", minutes))
        root.relax_and_requery = lambda target, report: calls.append(
            ("relax_and_requery", target is not None, report is not None)
        )
        root.open_official_waitlist = lambda: calls.append(("open_official_waitlist",))
        from result_card_dialog import ResultCardDialog
        dialog = ResultCardDialog(root, [(job, outcome)], stop_requested=True)
        try:
            dialog.update_idletasks()
            texts = list(dialog.action_buttons.keys())
            self.assertEqual(texts, ["continue_watch", "relax_requery", "open_waitlist"])
            self.assertEqual(
                [dialog.action_buttons[key].cget("text") for key in texts],
                ["继续蹲守", "放宽条件重查", "打开官方候补页"],
            )
            dialog.action_buttons["open_waitlist"].invoke()
            dialog.action_buttons["continue_watch"].invoke()
            self.assertIn(("open_official_waitlist",), calls)
            self.assertIn(("continue_watch", 10), calls)
        finally:
            try:
                dialog.destroy()
            except Exception:
                pass
            root.destroy()


if __name__ == "__main__":
    unittest.main()
