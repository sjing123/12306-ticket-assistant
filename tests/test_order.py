# -*- coding: utf-8 -*-
import unittest
from unittest.mock import patch

from errors import (
    AuthExpired, BusinessRejected, OrderUncertain, PassengerMatchError,
    ProtocolChanged, QueueEndedWithoutOrder,
)
from order import (
    build_passenger_strings, confirm, extract_order_ids, init_dc, js_date,
    match_passengers, probe_order_wait_once, wait_order,
)
from tests.helpers import make_response


class FakeSession:
    def __init__(self, *, post=None, get=None):
        self.post_responses = list(post or [])
        self.get_responses = list(get or [])
        self.calls = []

    def post(self, url, **kwargs):
        self.calls.append(("POST", url, kwargs))
        return self.post_responses.pop(0)

    def get(self, url, **kwargs):
        self.calls.append(("GET", url, kwargs))
        return self.get_responses.pop(0)


def sample_passenger(name="张三", id_no="110101199001011234", passenger_type="1"):
    return {
        "passenger_name": name,
        "passenger_id_type_code": "1",
        "passenger_id_no": id_no,
        "passenger_type": passenger_type,
        "phone_no": "13800000000",
        "allEncStr": "enc-" + name,
    }


class PassengerMatchingTest(unittest.TestCase):
    def test_all_requested_are_matched(self):
        pool = [sample_passenger("张三", "110101199001011234"),
                sample_passenger("李四", "110101199001015678")]
        chosen = match_passengers(pool, ["张三", "李四"], ticket_type="1")
        self.assertEqual([p["passenger_name"] for p in chosen], ["张三", "李四"])
        self.assertTrue(all(p["ticket_type"] == "1" for p in chosen))

    def test_missing_one_person_fails_instead_of_partial_order(self):
        pool = [sample_passenger("张三")]
        with self.assertRaises(PassengerMatchError):
            match_passengers(pool, ["张三", "李四"])

    def test_duplicate_name_is_ambiguous_and_not_overwritten(self):
        pool = [
            sample_passenger("同名", "110101199001011111"),
            sample_passenger("同名", "110101199001012222"),
        ]
        with self.assertRaises(PassengerMatchError):
            match_passengers(pool, ["同名"])
        # 用稳定键可以精确选中其中一人。
        from domain import passenger_key
        chosen = match_passengers(pool, [passenger_key(pool[1])])
        self.assertEqual(chosen[0]["passenger_id_no"], "110101199001012222")

    def test_duplicate_request_rejected(self):
        with self.assertRaises(PassengerMatchError):
            match_passengers([sample_passenger()], ["张三", "张三"])

    def test_student_ticket_requires_student_passenger(self):
        with self.assertRaises(PassengerMatchError):
            match_passengers([sample_passenger(passenger_type="1")], ["张三"], ticket_type="3")
        chosen = match_passengers([sample_passenger(passenger_type="3")], ["张三"], ticket_type="3")
        self.assertEqual(chosen[0]["ticket_type"], "3")
        # 学生买普通成人票是允许的。
        chosen = match_passengers([sample_passenger(passenger_type="3")], ["张三"], ticket_type="1")
        self.assertEqual(chosen[0]["ticket_type"], "1")


class PassengerStringTest(unittest.TestCase):
    def test_field_order_and_old_passenger_suffix(self):
        p = sample_passenger()
        p["ticket_type"] = "1"
        ticket_str, old_str = build_passenger_strings([p], "O")
        self.assertEqual(
            ticket_str,
            "O,0,1,张三,1,110101199001011234,13800000000,N,enc-张三",
        )
        self.assertEqual(old_str, "张三,1,110101199001011234,1_")

    def test_delimiter_in_server_value_is_rejected(self):
        p = sample_passenger()
        p["passenger_name"] = "bad,name"
        with self.assertRaises(ProtocolChanged):
            build_passenger_strings([p], "O")


class ProtocolTest(unittest.TestCase):
    def test_js_date(self):
        self.assertEqual(
            js_date("2026-12-20"),
            "Sun Dec 20 2026 00:00:00 GMT+0800 (China Standard Time)",
        )

    def test_init_dc_extracts_all_required_fields(self):
        html = (
            "<script>var globalRepeatSubmitToken = 'tok123';"
            "var form = {'key_check_isChange':'KEY','leftTicketStr':'LT',"
            "'train_location':'H7','ypInfoDetail':'YP'};</script>"
        )
        resp = make_response(text=html, headers={"Content-Type": "text/html"})
        extra = init_dc(FakeSession(post=[resp]))
        self.assertEqual(extra, {
            "token": "tok123", "key_check_isChange": "KEY",
            "leftTicketStr": "LT", "train_location": "H7", "ypInfoDetail": "YP",
        })

    def test_init_dc_login_page(self):
        resp = make_response(
            text="<input type='password'>用户登录",
            headers={"Content-Type": "text/html"},
            url="https://kyfw.12306.cn/otn/resources/login.html",
        )
        with self.assertRaises(AuthExpired):
            init_dc(FakeSession(post=[resp]))

    def test_init_dc_missing_field_is_protocol_change(self):
        html = "var globalRepeatSubmitToken = 'tok'; var x = {'key_check_isChange':'K'};"
        resp = make_response(text=html, headers={"Content-Type": "text/html"})
        with self.assertRaises(ProtocolChanged):
            init_dc(FakeSession(post=[resp]))

    def test_confirm_explicit_false_is_business_rejected(self):
        resp = make_response(json_body={
            "status": True, "data": {"submitStatus": False, "errMsg": "余票不足"},
        })
        extra = {"key_check_isChange": "K", "leftTicketStr": "L", "train_location": "H"}
        with self.assertRaises(BusinessRejected):
            confirm(FakeSession(post=[resp]), "tok", "t", "o", extra)

    def test_confirm_status_false_login_is_auth_expired(self):
        resp = make_response(json_body={"status": False, "messages": ["请登录"]})
        extra = {"key_check_isChange": "K", "leftTicketStr": "L", "train_location": "H"}
        with self.assertRaises(AuthExpired):
            confirm(FakeSession(post=[resp]), "tok", "t", "o", extra)

    def test_extract_order_ids_only_known_keys(self):
        data = {
            "orders": [{"orderId": "E123", "passengerId": "999"}],
            "orderCacheDTO": {"orderNo": 456, "message": {"order_id": "bad?"}},
            "other": {"id": "not-order"},
        }
        self.assertEqual(extract_order_ids(data), {"E123", "456", "bad?"})

    def test_extract_one_canonical_id_when_same_object_has_two_fields(self):
        data = {"orderNo": "SECONDARY", "orderId": "CANONICAL"}
        self.assertEqual(extract_order_ids(data), {"CANONICAL"})

    def test_extract_order_ids_supports_sequence_no(self):
        """12306 未完成订单接口的真实字段名是 orderDBList[].sequence_no。"""
        data = {"orderDBList": [
            {"sequence_no": "E315669681", "train_code_page": "G1"},
            {"sequenceNo": "E222", "orderDate": "2026-12-15"},
        ]}
        self.assertEqual(extract_order_ids(data), {"E315669681", "E222"})


class WaitOrderTest(unittest.TestCase):
    def test_wait_until_order_id(self):
        sess = FakeSession(get=[
            make_response(json_body={"status": True, "data": {"waitTime": -100}}),
            make_response(json_body={"status": True, "data": {"orderId": "E888"}}),
        ])
        with patch("order.time.sleep", return_value=None):
            self.assertEqual(wait_order(sess, timeout=5), "E888")

    def test_timeout_is_uncertain_not_business_failure(self):
        sess = FakeSession(get=[make_response(
            json_body={"status": True, "data": {"waitTime": 5}},
        )])
        with patch("order.time.sleep", return_value=None), patch(
            "order.time.monotonic", side_effect=[0.0, 0.001, 2.0]
        ):
            with self.assertRaises(OrderUncertain):
                wait_order(sess, timeout=0.05)

    def test_queue_end_minus_one_is_explicit_no_order(self):
        sess = FakeSession(get=[make_response(
            json_body={"status": True, "data": {"waitTime": -1}},
        )])
        with patch("order.last_queue_message", return_value="无票"):
            with self.assertRaises(QueueEndedWithoutOrder):
                wait_order(sess, timeout=5)

    def test_probe_once_returns_order_id_as_ordered(self):
        sess = FakeSession(get=[make_response(
            json_body={"status": True, "data": {"orderId": "E777", "waitTime": 0}},
        )])
        self.assertEqual(probe_order_wait_once(sess), ("ordered", "E777"))
        self.assertEqual(len(sess.calls), 1)

    def test_probe_once_returns_no_order_only_on_minus_one(self):
        sess = FakeSession(get=[make_response(
            json_body={"status": True, "data": {"waitTime": -1}},
        )])
        with patch("order.last_queue_message", return_value="排队已结束"):
            self.assertEqual(probe_order_wait_once(sess), ("no_order", "排队已结束"))
        self.assertEqual(len(sess.calls), 1)

    def test_probe_once_keeps_pending_on_other_wait_time(self):
        sess = FakeSession(get=[make_response(
            json_body={"status": True, "data": {"waitTime": 5}},
        )])
        verdict, detail = probe_order_wait_once(sess)
        self.assertEqual(verdict, "pending")
        self.assertIn("waitTime=5", detail)
        self.assertEqual(len(sess.calls), 1)

    def test_probe_once_keeps_pending_when_wait_time_missing(self):
        sess = FakeSession(get=[make_response(
            json_body={"status": True, "data": {}},
        )])
        verdict, detail = probe_order_wait_once(sess)
        self.assertEqual(verdict, "pending")
        self.assertIn("缺失", detail)


if __name__ == "__main__":
    unittest.main()
