# -*- coding: utf-8 -*-
"""智能候选组合与开售前条件体检。"""
from datetime import datetime
import unittest

from candidate_plan import build_candidate_plan, summarize_plan
from domain import TripTarget


def _target(**overrides):
    data = dict(
        from_station="广州南，广州", to_station="长沙，长沙南",
        from_code="IZQ", to_code="CSQ", train_date="2099-01-01",
        from_options=(("广州南", "IZQ"), ("广州", "GZQ")),
        to_options=(("长沙", "CSQ"), ("长沙南", "CWQ")),
        seats=("二等座", "一等座"), passengers=("张三",),
        depart_from="06:00", depart_to="07:59",
        arrive_from="09:00", arrive_to="11:00",
    )
    data.update(overrides)
    return TripTarget(**data)


class CandidatePlanTest(unittest.TestCase):
    def test_cross_product_ranked_by_route_then_seat(self):
        plan = build_candidate_plan(_target(), now=datetime(2026, 12, 22, 12, 0))
        self.assertEqual(len(plan.combos), 8)
        self.assertEqual(
            [(c.from_station, c.to_station, c.seat) for c in plan.combos[:4]],
            [
                ("广州南", "长沙", "二等座"), ("广州南", "长沙", "一等座"),
                ("广州南", "长沙南", "二等座"), ("广州南", "长沙南", "一等座"),
            ],
        )
        self.assertTrue(plan.ok)
        self.assertTrue(any(i.code == "MULTI_STATION" for i in plan.issues))

    def test_narrow_time_window_and_missing_sale_time_warn(self):
        plan = build_candidate_plan(
            _target(depart_from="06:40", depart_to="06:40"),
            now=datetime(2026, 12, 22, 12, 0),
        )
        codes = {issue.code for issue in plan.issues}
        self.assertIn("NARROW_DEPART_WINDOW", codes)
        self.assertIn("NO_SALE_TIME", codes)
        self.assertIn("未设置开售时间", summarize_plan(plan))

    def test_missing_passenger_and_train_type_mismatch_warn(self):
        plan = build_candidate_plan(
            _target(passengers=(), seats=("硬座",), train_types=("GC",)),
            now=datetime(2026, 12, 22, 12, 0),
        )
        codes = {issue.code for issue in plan.issues}
        self.assertIn("NO_PASSENGERS", codes)
        self.assertIn("SEAT_TRAIN_TYPE_MISMATCH", codes)

    def test_sale_time_past_and_soon(self):
        past = build_candidate_plan(
            _target(), now=datetime(2026, 12, 22, 12, 16),
            sale_date="2026-12-22", sale_time="12:15",
        )
        self.assertIn("SALE_TIME_PAST", {i.code for i in past.issues})
        soon = build_candidate_plan(
            _target(), now=datetime(2026, 12, 22, 12, 14, 30),
            sale_date="2026-12-22", sale_time="12:15",
        )
        self.assertIn("SALE_SOON", {i.code for i in soon.issues})


if __name__ == "__main__":
    unittest.main()
