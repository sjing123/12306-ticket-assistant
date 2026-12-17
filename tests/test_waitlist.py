# -*- coding: utf-8 -*-
"""官方候补只读识别与引导测试：不访问 12306，不提交候补或订单。"""
import os
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

from domain import MODE_WATCH, RunnerJob, RuntimePolicy, TripTarget
from engine import AccountRunner, CommitGate, CriticalTracker
from app import App as DesktopApp
from query import (
    candidate_and_waitlist_report, candidate_report, parse_row,
    seat_waitlist_available, waitlist_candidates,
)
from state import OrderJournal
from tests.helpers import make_ticket_field_row


class DummyNotifier:
    def __init__(self):
        self.messages = []

    def send(self, title, text):
        self.messages.append((title, text))
        return True


def make_waitlist_ticket(code="G2", **overrides):
    ticket = {
        "train_no": "5l000" + code,
        "train_code": code,
        "from_code": "CSQ",
        "to_code": "SYQ",
        "start_time": "09:00",
        "arrive_time": "13:00",
        "duration": "04:00",
        "can_buy": "N",
        "secret_str": "",
        "button_text": "预订",
        "seats": {"二等座": 0, "一等座": 0, "商务座": 0},
        "seat_status": {"二等座": "无", "一等座": "无", "商务座": "无"},
        "seat_types": "OM9",
        "houbu_train_flag": "1",
        "houbu_seat_limit": "",
    }
    ticket.update(overrides)
    return ticket


def filter_kwargs(**overrides):
    values = {
        "trains": None,
        "seats": ("二等座",),
        "passenger_count": 1,
        "exclude_trains": (),
        "train_types": ("GC", "D", "OTHER"),
        "depart_from": "00:00", "depart_to": "23:59",
        "arrive_from": "00:00", "arrive_to": "23:59",
        "sort_by": "departure_asc",
    }
    values.update(overrides)
    return values


class WaitlistParsingTest(unittest.TestCase):
    def test_parse_row_keeps_raw_seat_state_and_waitlist_fields(self):
        row = make_ticket_field_row(seat_overrides={
            1: "预订", 30: "候补", 37: "1", 38: "M",
        })
        ticket = parse_row(row)
        self.assertEqual(ticket["seat_status"]["二等座"], "候补")
        self.assertEqual(ticket["seats"]["二等座"], 0)
        self.assertEqual(ticket["seat_status"]["一等座"], "2")
        self.assertEqual(ticket["seats"]["一等座"], 2)
        self.assertEqual(ticket["button_text"], "预订")
        self.assertEqual(ticket["houbu_train_flag"], "1")
        self.assertEqual(ticket["houbu_seat_limit"], "M")

    def test_literal_waitlist_marker_is_recognized(self):
        ticket = make_waitlist_ticket(
            houbu_train_flag="0", seat_status={"二等座": "候补", "一等座": "无", "商务座": "无"},
        )
        self.assertTrue(seat_waitlist_available(ticket, "二等座"))

    def test_flag_and_empty_inventory_without_limit_is_recognized(self):
        ticket = make_waitlist_ticket(houbu_seat_limit="M")
        self.assertTrue(seat_waitlist_available(ticket, "二等座"))
        self.assertFalse(seat_waitlist_available(ticket, "一等座"))  # 候补已满席别

    def test_direct_inventory_unknown_flag_suspended_or_missing_seat_type_is_not_waitlist(self):
        available = make_waitlist_ticket(
            seats={"二等座": 3, "一等座": 2, "商务座": 0},
            seat_status={"二等座": "有", "一等座": "2", "商务座": "无"},
        )
        self.assertFalse(seat_waitlist_available(available, "二等座"))
        self.assertFalse(seat_waitlist_available(make_waitlist_ticket(houbu_train_flag="0"), "二等座"))
        self.assertFalse(seat_waitlist_available(
            make_waitlist_ticket(button_text="列车运行图调整,暂停发售"), "二等座",
        ))
        self.assertFalse(seat_waitlist_available(make_waitlist_ticket(seat_types=""), "二等座"))
        self.assertFalse(seat_waitlist_available(
            make_waitlist_ticket(seat_status={"二等座": "1", "一等座": "无", "商务座": "无"}), "二等座",
        ))


class WaitlistFilteringTest(unittest.TestCase):
    def test_direct_and_waitlist_are_separate_and_waitlist_never_consumes_direct_results(self):
        direct = make_waitlist_ticket(
            "G1", can_buy="Y", secret_str="secret-g1",
            seats={"二等座": 3, "一等座": 0, "商务座": 0},
            seat_status={"二等座": "3", "一等座": "无", "商务座": "无"},
        )
        waitlisted = make_waitlist_ticket("G3")
        tickets = [direct, waitlisted]
        results, waitlist, report = candidate_and_waitlist_report(
            tickets, **filter_kwargs(),
        )
        self.assertEqual([(t["train_code"], seat) for t, seat in results], [("G1", "二等座")])
        self.assertEqual([(t["train_code"], seat) for t, seat in waitlist], [("G3", "二等座")])
        self.assertEqual(results[0][0]["secret_str"], "secret-g1")
        self.assertEqual(report["waitlist"], {"candidates": 1, "trains": 1})
        self.assertEqual(report["waitlist_examples"][0]["train_code"], "G3")
        direct_only, direct_report = candidate_report(tickets, **filter_kwargs())
        self.assertEqual(direct_only, results)
        self.assertEqual(direct_report["waitlist"]["candidates"], 1)
        self.assertEqual([(t["train_code"], seat) for t, seat in waitlist_candidates(tickets, **filter_kwargs())],
                         [("G3", "二等座")])

    def test_waitlist_candidate_respects_train_exclude_type_and_time_filters(self):
        tickets = [make_waitlist_ticket("G3"), make_waitlist_ticket("D5")]
        for kwargs in (
            {"trains": ("G1",)},
            {"exclude_trains": ("G3", "D5")},
            {"train_types": ("GC",)},
            {"depart_from": "10:00"},
        ):
            _direct, waitlist, _report = candidate_and_waitlist_report(
                tickets, **filter_kwargs(**kwargs),
            )
            if kwargs.get("train_types") == ("GC",):
                self.assertEqual([t["train_code"] for t, _ in waitlist], ["G3"])
            else:
                self.assertEqual(waitlist, [])

    def test_partial_inventory_for_group_does_not_claim_waitlist_eligibility(self):
        ticket = make_waitlist_ticket(
            can_buy="Y", secret_str="secret",
            seats={"二等座": 1, "一等座": 0, "商务座": 0},
            seat_status={"二等座": "1", "一等座": "无", "商务座": "无"},
        )
        _direct, waitlist, _report = candidate_and_waitlist_report(
            [ticket], **filter_kwargs(passenger_count=2),
        )
        self.assertEqual(waitlist, [])

    def test_empty_preview_guidance_explains_waitlist_is_manual(self):
        target = TripTarget("长沙", "邵阳", "CSQ", "SYQ", "2099-01-02", passengers=("张三",))
        report = {
            "waitlist": {"candidates": 1, "trains": 1},
            "waitlist_examples": [{"train_code": "G3", "start_time": "09:00", "seat": "二等座"}],
        }
        text = DesktopApp._preview_empty_detail(target, report)
        self.assertIn("官方候补提示（仅供引导，本程序不会自动提交候补）", text)
        self.assertIn("本次识别到 1 个可候补", text)
        self.assertIn("G3 09:00 二等座", text)
        self.assertIn("手动选择并提交候补", text)
        self.assertIn("避免候补兑现与普通购票产生重复订单", text)
        no_waitlist = DesktopApp._preview_empty_detail(target, {})
        self.assertIn("本次接口返回中没有识别到符合当前筛选条件的候补组合", no_waitlist)
        self.assertIn("不会自动提交候补", no_waitlist)


class WaitlistEngineNoticeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.journal = OrderJournal(os.path.join(self.tmp.name, "orders.db"))

    def tearDown(self):
        self.tmp.cleanup()

    def test_poll_only_notifies_guidance_and_never_submits(self):
        target = TripTarget(
            "长沙", "邵阳", "CSQ", "SYQ", "2099-01-02",
            trains=(), seats=("二等座",), passengers=("张三",), max_retry=2,
        )
        job = RunnerJob("测试账号", "cookie", target, MODE_WATCH)
        notifier = DummyNotifier()
        runner = AccountRunner(
            job, RuntimePolicy(poll_interval=0.001, jitter=0.0, hit_notice_interval=30.0),
            notifier, self.journal, CommitGate(True), CriticalTracker(), threading.Event(),
            session_factory=lambda cookie: object(),
        )
        runner._execute_order = MagicMock()
        ticket = make_waitlist_ticket("G3")
        with patch.multiple(
            "engine",
            discover_query_path=MagicMock(return_value="https://example.invalid/query"),
            query=MagicMock(return_value=([ticket], "")),
        ):
            outcome = runner._poll_loop(object())
        self.assertEqual(outcome.kind, "exhausted")
        runner._execute_order.assert_not_called()
        self.assertEqual([title for title, _ in notifier.messages], ["12306 官方候补提示"])
        text = notifier.messages[0][1]
        self.assertIn("G3", text)
        self.assertIn("不会自动提交候补", text)
        self.assertIn("手动提交候补", text)
        self.assertTrue(any(e["event"] == "waitlist_notice" for e in runner.timeline.events))


if __name__ == "__main__":
    unittest.main()
