# -*- coding: utf-8 -*-
"""预售期内未起售车次：只读查询应展示并标注官方起售时间。"""
import unittest

from query import candidate_and_waitlist_report, is_presale_ticket, sale_time_text


def _presale_ticket():
    return {
        "train_no": "5l000T1669", "train_code": "T1669",
        "from_code": "CSQ", "to_code": "SYQ", "start_time": "06:40",
        "arrive_time": "07:30", "duration": "00:50",
        "can_buy": "IS_TIME_NOT_BUY", "button_text": "15点45分起售",
        "secret_str": "", "houbu_train_flag": "1", "houbu_seat_limit": "",
        "seat_types": "OM9", "seats": {"二等座": 0, "一等座": 0},
        "seat_status": {"二等座": "*", "一等座": "*"},
    }


class PresaleVisibilityTest(unittest.TestCase):
    def test_sale_time_parser(self):
        self.assertEqual(sale_time_text({"button_text": "15点45分起售"}), "15:45")
        self.assertEqual(sale_time_text({"button_text": "15:45起售"}), "15:45")
        self.assertEqual(sale_time_text({"button_text": "17点05分起售"}), "17:05")
        self.assertEqual(sale_time_text({"button_text": "预订"}), "")

    def test_presale_ticket_is_reported_not_as_not_bookable(self):
        found, waitlist, report = candidate_and_waitlist_report(
            [_presale_ticket()], trains=[], seats=["二等座", "一等座"],
            passenger_count=1, depart_from="06:00", depart_to="07:00",
        )
        self.assertEqual(found, [])
        self.assertEqual(waitlist, [])
        self.assertEqual(report["presale_count"], 1)
        item = report["presale"][0]
        self.assertEqual(item["train_code"], "T1669")
        self.assertEqual(item["sale_time"], "15:45")
        self.assertEqual(item["seats"], ["二等座", "一等座"])
        self.assertEqual(report["removed"]["not_bookable"], 0)

    def test_presale_ticket_still_respects_filters(self):
        _f, _w, report = candidate_and_waitlist_report(
            [_presale_ticket()], trains=[], seats=["二等座"],
            depart_from="08:00", depart_to="09:00",
        )
        self.assertEqual(report["presale_count"], 0)
        self.assertEqual(report["removed"]["depart_time"], 1)
        self.assertTrue(is_presale_ticket(_presale_ticket()))


if __name__ == "__main__":
    unittest.main()
