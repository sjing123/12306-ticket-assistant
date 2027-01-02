# -*- coding: utf-8 -*-
"""开抢前条件检查清单（P2-2）：红/黄/绿/蓝分级与关键提醒。"""
from __future__ import annotations

import unittest
from types import SimpleNamespace

from domain import RunnerJob, TripTarget
from preflight import build_preflight_checklist, format_checklist_text


class PreflightChecklistTest(unittest.TestCase):
    def _target(self, *, sale_time="12:45", sale_date="2099-01-20", passengers=("张三",)):
        return TripTarget(
            "北京南", "上海虹桥", "VNP", "AOH", "2099-01-20",
            seats=("二等座",), passengers=passengers,
            sale_time=sale_time, sale_date=sale_date, presale_days=15,
        )

    def _job(self, target):
        return RunnerJob("账号A", "cookie", target, "sale")

    def _sale_cfg(self, **overrides):
        cfg = {
            "sale_window_seconds": 30, "sale_lead_seconds": 20,
            "sale_interval": 3.0, "turbo_sale": False,
            "post_window_fast_seconds": 0.0, "post_window_interval": 2.0,
        }
        cfg.update(overrides)
        return cfg

    def test_all_good_checklist_is_green_and_contains_expected_items(self):
        from server_clock import sale_start_datetime
        target = self._target()
        sale_epoch = sale_start_datetime(target).timestamp()
        checklist = build_preflight_checklist(
            chosen=["账号A"], account_status={"账号A": "有效"},
            jobs=[self._job(target)], sale_cfg=self._sale_cfg(), interval=4.0,
            now=sale_epoch - 100.0,
            last_sync={"offset": -0.02, "uncertainty": 0.03, "kind": "precise"},
            skipped=[],
        )
        self.assertEqual(checklist["overall"], "ok")
        titles = [item["title"] for item in checklist["items"]]
        for title in ("账号登录", "乘车人", "服务器校时", "开售节奏", "待命提前量", "候补与支付提醒"):
            self.assertIn(title, titles)
        text = format_checklist_text(checklist)
        self.assertIn("[正常]", text)
        self.assertIn("预估约 10 次查票", text)
        self.assertIn("候补与支付提醒", text)

    def test_warnings_for_invalid_account_no_sync_turbo_and_post_window(self):
        from server_clock import sale_start_datetime
        target = self._target()
        sale_epoch = sale_start_datetime(target).timestamp()
        checklist = build_preflight_checklist(
            chosen=["账号A", "账号B"], account_status={"账号A": "有效", "账号B": "失效"},
            jobs=[self._job(target)],
            sale_cfg=self._sale_cfg(
                turbo_sale=True, post_window_fast_seconds=300,
            ),
            interval=4.0, now=sale_epoch - 100.0, last_sync=None,
            skipped=["账号B 登录失效"],
        )
        self.assertEqual(checklist["overall"], "warn")
        by_title = {item["title"]: item for item in checklist["items"]}
        self.assertEqual(by_title["账号登录"]["level"], "warn")
        self.assertIn("账号B", by_title["账号登录"]["detail"])
        self.assertEqual(by_title["服务器校时"]["level"], "warn")
        self.assertEqual(by_title["开售节奏"]["level"], "warn")
        self.assertIn("极速开售已开启", by_title["开售节奏"]["detail"])
        self.assertIn("41 次开售边界探测", by_title["开售节奏"]["detail"])
        self.assertIn("缓速档 300 秒", by_title["开售节奏"]["detail"])
        self.assertIn("自动跳过", by_title)
        self.assertEqual(by_title["候补与支付提醒"]["level"], "info")

    def test_missing_passengers_is_error_and_past_sale_is_warn(self):
        from server_clock import sale_start_datetime
        target = self._target(passengers=())
        sale_epoch = sale_start_datetime(target).timestamp()
        checklist = build_preflight_checklist(
            chosen=["账号A"], account_status={"账号A": "有效"},
            jobs=[self._job(target)], sale_cfg=self._sale_cfg(), interval=4.0,
            now=sale_epoch + 40.0, last_sync=None,
        )
        self.assertEqual(checklist["overall"], "error")
        by_title = {item["title"]: item for item in checklist["items"]}
        self.assertEqual(by_title["乘车人"]["level"], "error")
        self.assertEqual(by_title["待命提前量"]["level"], "warn")
        self.assertIn("开售时刻已过", by_title["待命提前量"]["detail"])

    def test_scenario_snapshot_hint(self):
        from server_clock import sale_start_datetime
        target = self._target()
        sale_epoch = sale_start_datetime(target).timestamp()
        cfg = self._sale_cfg()
        cfg["_from_scenario"] = True
        checklist = build_preflight_checklist(
            chosen=["账号A"], account_status={"账号A": "有效"},
            jobs=[self._job(target)], sale_cfg=cfg, interval=4.0,
            now=sale_epoch - 100.0,
            last_sync={"offset": 0.0, "uncertainty": 0.4, "kind": "coarse"},
        )
        by_title = {item["title"]: item for item in checklist["items"]}
        self.assertIn("场景快照节奏", by_title)
        self.assertEqual(by_title["服务器校时"]["level"], "warn")


if __name__ == "__main__":
    unittest.main()
