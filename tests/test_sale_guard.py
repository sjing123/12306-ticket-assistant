# -*- coding: utf-8 -*-
"""开售日期估算、过期强提醒与未命中诊断回归（全部离线）。"""
import os
import tempfile
import threading
import unittest
from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import app as app_module
from domain import MODE_SALE, MODE_WATCH, RunnerJob, RuntimePolicy, TripTarget
from engine import (
    AccountRunner, CommitGate, CriticalTracker, no_hit_reason_text,
)
from query import candidate_and_waitlist_report
from server_clock import estimate_sale_date, parse_china_datetime, sale_start_datetime
from state import OrderJournal
from tests.test_waitlist import DummyNotifier, filter_kwargs, make_waitlist_ticket


class PresaleDateGuardTest(unittest.TestCase):
    def test_inclusive_presale_date_for_dialog_recalc_and_cli(self):
        # 2027-01-01 的票，预售期 15 天（含当天），可售首日为 2026-12-18。
        self.assertEqual(estimate_sale_date(date(2027, 1, 1), 15), date(2026, 12, 18))
        self.assertEqual(estimate_sale_date(date(2027, 1, 1), 1), date(2027, 1, 1))
        with self.assertRaises(ValueError):
            estimate_sale_date(date(2027, 1, 1), 0)
        target = TripTarget(
            "汉口", "宜昌东", "HKN", "HAN", "2027-01-01",
            sale_time="12:15", presale_days=15,
        )
        self.assertEqual(
            sale_start_datetime(target).strftime("%Y-%m-%d %H:%M"),
            "2026-12-18 12:15",
        )
        explicit = TripTarget(
            "汉口", "宜昌东", "HKN", "HAN", "2027-01-01",
            sale_date="2026-12-19", sale_time="12:15", presale_days=15,
        )
        self.assertEqual(sale_start_datetime(explicit).strftime("%Y-%m-%d %H:%M"),
                         "2026-12-19 12:15")

    def test_expired_notice_is_specific_and_future_has_none(self):
        now = parse_china_datetime("2026-12-18", "12:13:24").timestamp()
        expired = parse_china_datetime("2026-12-17", "12:15:00")
        notice = app_module._sale_expired_notice(expired, now)
        self.assertIn("开售时间已过", notice)
        self.assertIn("2026-12-17 12:15:00", notice)
        self.assertIn("23 小时 58 分钟", notice)
        self.assertIn("核对 12306 官方", notice)
        future = parse_china_datetime("2026-12-18", "12:15:00")
        self.assertEqual(app_module._sale_expired_notice(future, now), "")
        self.assertEqual(app_module._sale_expired_notice(expired, expired.timestamp()), "")

    def test_short_lead_notice_thresholds_and_mode_banner_text(self):
        sale = parse_china_datetime("2026-12-18", "12:15:00")
        ts = sale.timestamp()
        self.assertEqual(app_module._sale_short_lead_notice(sale, ts - 90), "")
        notice = app_module._sale_short_lead_notice(sale, ts - 30)
        self.assertIn("仅剩约 30 秒", notice)
        self.assertIn("2–3 分钟", notice)
        self.assertEqual(app_module._sale_short_lead_notice(sale, ts + 1), "")
        self.assertIn("真实开售抢票", app_module.sale_mode_banner_text(False))
        self.assertIn("只读观测", app_module.sale_mode_banner_text(True))
        public_banner = app_module.sale_mode_banner_text(False, show_observe_hint=False)
        self.assertIn("真实开售抢票", public_banner)
        self.assertNotIn("只读观测", public_banner)

    def _fake_dialog(self, sale_dt):
        fake = SimpleNamespace()
        fake._parse_timing = lambda: (sale_dt, "2026-12-17", "12:15", 20, 180, 3, 15)
        fake.app = SimpleNamespace(
            sale_cfg={}, _save_preferences=MagicMock(), start=MagicMock(),
        )
        fake.destroy = MagicMock()
        return fake

    def test_start_requires_confirmation_when_sale_time_expired(self):
        expired = parse_china_datetime("2026-12-17", "12:15:00")
        fake = self._fake_dialog(expired)
        with patch.object(app_module.messagebox, "askyesno", return_value=False) as ask:
            app_module.SaleModeDialog._start(fake)
        ask.assert_called_once()
        self.assertIn("开售时间已过", ask.call_args.args[0])
        fake.destroy.assert_not_called()
        fake.app.start.assert_not_called()
        self.assertEqual(fake.app.sale_cfg, {})

    def test_start_proceeds_after_confirmation_or_for_future_sale(self):
        expired = parse_china_datetime("2026-12-17", "12:15:00")
        fake = self._fake_dialog(expired)
        with patch.object(app_module.messagebox, "askyesno", return_value=True) as ask:
            app_module.SaleModeDialog._start(fake)
        ask.assert_called_once()
        fake.destroy.assert_called_once()
        fake.app.start.assert_called_once_with(MODE_SALE)
        future = parse_china_datetime("2099-12-17", "12:15:00")
        fake = self._fake_dialog(future)
        with patch.object(app_module.messagebox, "askyesno") as ask:
            app_module.SaleModeDialog._start(fake)
        ask.assert_not_called()
        fake.app.start.assert_called_once_with(MODE_SALE)

    def test_start_with_short_lead_asks_for_confirmation(self):
        sale_dt = parse_china_datetime("2099-12-17", "12:15:00")
        sale_ts = sale_dt.timestamp()
        with patch.object(app_module.time, "time", return_value=sale_ts - 30):
            fake = self._fake_dialog(sale_dt)
            with patch.object(app_module.messagebox, "askyesno", return_value=False) as ask:
                app_module.SaleModeDialog._start(fake)
            ask.assert_called_once()
            self.assertIn("开售时间很近", ask.call_args.args[0])
            self.assertIn("仅剩约 30 秒", ask.call_args.args[1])
            fake.app.start.assert_not_called()
            fake.destroy.assert_not_called()
            fake = self._fake_dialog(sale_dt)
            with patch.object(app_module.messagebox, "askyesno", return_value=True) as ask:
                app_module.SaleModeDialog._start(fake)
            ask.assert_called_once()
            fake.destroy.assert_called_once()
            fake.app.start.assert_called_once_with(MODE_SALE)


class NoHitDiagnosticsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.journal = OrderJournal(os.path.join(self.tmp.name, "orders.db"))

    def tearDown(self):
        self.tmp.cleanup()

    def test_report_keeps_unbookable_train_example(self):
        ticket = make_waitlist_ticket(
            "K3077", start_time="11:00", arrive_time="13:07",
            can_buy="N", secret_str="", houbu_seat_limit="MO",
        )
        direct, waitlist, report = candidate_and_waitlist_report(
            [ticket], **filter_kwargs(
                trains=("K3077",), depart_from="10:45", depart_to="11:15",
                arrive_from="12:52", arrive_to="13:22",
            ),
        )
        self.assertEqual(direct, [])
        self.assertEqual(waitlist, [])  # 二等座在候补已满名单（MO）中，只读不得误报
        self.assertEqual(report["removed"]["not_bookable"], 1)
        self.assertEqual(report["examples"]["not_bookable"][0]["train_code"], "K3077")
        text = no_hit_reason_text(report)
        self.assertIn("暂不可订/无票 1 趟（如 K3077 11:00）", text)

    def test_poll_status_and_log_explain_target_and_neighbor_filter(self):
        target = TripTarget(
            "汉口", "宜昌东", "HKN", "HAN", "2099-01-01",
            trains=("K3077",), seats=("二等座",), passengers=("张三",),
            depart_from="10:45", depart_to="11:15",
            arrive_from="12:52", arrive_to="13:22", max_retry=1,
        )
        job = RunnerJob("测试账号", "cookie", target, MODE_WATCH)
        notifier = DummyNotifier()
        statuses = []
        runner = AccountRunner(
            job, RuntimePolicy(poll_interval=0.001, jitter=0.0),
            notifier, self.journal, CommitGate(True), CriticalTracker(), threading.Event(),
            session_factory=lambda cookie: object(),
            on_status=lambda _job, state, detail: statuses.append((state, detail)),
        )
        runner._execute_order = MagicMock()
        blocked_target = make_waitlist_ticket(
            "K3077", start_time="11:00", arrive_time="13:07",
            from_code="HKN", to_code="HAN", can_buy="N", secret_str="", houbu_seat_limit="MO",
        )
        # 有票但到达 12:51，比目标到达容差下限 12:52 早 1 分钟。
        neighbor = make_waitlist_ticket(
            "K3253", start_time="10:50", arrive_time="12:51",
            from_code="HKN", to_code="HAN",
            can_buy="Y", secret_str="secret-k3253", houbu_train_flag="0",
            seats={"二等座": 99, "一等座": 0, "商务座": 0},
            seat_status={"二等座": "有", "一等座": "无", "商务座": "无"},
        )
        with patch.multiple(
            "engine",
            discover_query_path=MagicMock(return_value="https://example.invalid/query"),
            query=MagicMock(return_value=([blocked_target, neighbor], "")),
        ), self.assertLogs("ticket12306.engine", level="INFO") as captured:
            outcome = runner._poll_loop(object())
        self.assertEqual(outcome.kind, "exhausted")
        runner._execute_order.assert_not_called()
        self.assertEqual(notifier.messages, [])
        detail = next(text for state, text in statuses if state == "监控中" and "未命中" in text)
        self.assertIn("暂不可订/无票 1 趟（如 K3077 11:00）", detail)
        self.assertIn("优先名单外：到达时间窗排除 1 趟（如 K3253 12:51）", detail)
        combined = "\n".join(captured.output)
        self.assertIn("轮询 #1 未命中", combined)
        self.assertIn("暂不可订/无票 1 趟", combined)
        self.assertIn("到达时间窗排除 1 趟（如 K3253 12:51）", combined)


if __name__ == "__main__":
    unittest.main()
