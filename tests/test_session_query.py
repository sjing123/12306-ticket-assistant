# -*- coding: utf-8 -*-
import unittest

from errors import (
    AuthExpired, BusinessRejected, EndpointUnavailable, ProtocolChanged,
    RateLimited, TransientNetworkError,
)
from query import (
    QUERY_URL, RowFormatError, discover_query_path, parse_row, pick,
    resolve_query_url, query,
)
from session import RailSession, read_json, missing_from_jar
from tests.helpers import make_response, make_ticket_field_row


class FakeQuerySession:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.response


class ResponseClassificationTest(unittest.TestCase):
    def test_success_requires_dict(self):
        resp = make_response(json_body={"status": True, "data": {"x": 1}})
        self.assertEqual(read_json(resp, "step")["data"]["x"], 1)

    def test_rate_limited_and_retry_after(self):
        resp = make_response(status=429, headers={"Retry-After": "7"})
        with self.assertRaises(RateLimited) as ctx:
            read_json(resp, "step")
        self.assertEqual(ctx.exception.retry_after, 7.0)

    def test_server_errors_and_missing_endpoint(self):
        with self.assertRaises(TransientNetworkError):
            read_json(make_response(status=502, text="bad gateway"), "step")
        with self.assertRaises(EndpointUnavailable):
            read_json(make_response(status=404, text="not found"), "step")

    def test_html_login_page_maps_to_auth_expired(self):
        resp = make_response(
            text="<html><body>用户登录 <input type=\"password\"></body></html>",
            headers={"Content-Type": "text/html; charset=utf-8"},
            url="https://kyfw.12306.cn/otn/resources/login.html",
        )
        with self.assertRaises(AuthExpired):
            read_json(resp, "查询")

    def test_non_login_html_maps_to_protocol_changed(self):
        resp = make_response(
            text="<html><body>系统维护</body></html>",
            headers={"Content-Type": "text/html; charset=utf-8"},
        )
        with self.assertRaises(ProtocolChanged):
            read_json(resp, "查询")

    def test_business_status_false(self):
        resp = make_response(json_body={"status": False, "messages": ["余票不足"]})
        with self.assertRaises(BusinessRejected):
            read_json(resp, "确认")
        login_resp = make_response(json_body={"status": False, "messages": ["请登录"]})
        with self.assertRaises(AuthExpired):
            read_json(login_resp, "确认")

    def test_missing_or_invalid_status_is_protocol_changed(self):
        with self.assertRaises(ProtocolChanged):
            read_json(make_response(json_body={"data": {"x": 1}}), "step")
        with self.assertRaises(ProtocolChanged):
            read_json(make_response(json_body={"status": "maybe"}), "step")

    def test_invalid_json_is_protocol_changed(self):
        with self.assertRaises(ProtocolChanged):
            read_json(make_response(text="{broken"), "step")


class RailSessionBasicsTest(unittest.TestCase):
    def test_cookie_parsing_and_missing_fields(self):
        sess = RailSession("JSESSIONID=abc; tk=x=y; RAIL_DEVICEID=dev", min_interval=1)
        try:
            self.assertEqual(sess.missing(), [])
            self.assertIn("tk=x=y", sess.cookie_header())
            self.assertEqual(missing_from_jar({"JSESSIONID": "1"}), ["tk/uamtk"])
        finally:
            sess.close()

    def test_no_manual_br_encoding(self):
        sess = RailSession(min_interval=1)
        try:
            self.assertNotIn("br", str(sess.http.headers.get("Accept-Encoding", "")))
            self.assertGreaterEqual(sess.transaction_interval, 0.1)
        finally:
            sess.close()


class QueryParsingTest(unittest.TestCase):
    def test_parse_row_and_unquote(self):
        ticket = parse_row(make_ticket_field_row())
        self.assertEqual(ticket["train_code"], "G1")
        self.assertEqual(ticket["secret_str"], "abc+def")
        self.assertEqual(ticket["seats"]["二等座"], 3)
        self.assertEqual(ticket["seats"]["一等座"], 2)

    def test_parse_row_rejects_short_or_unnamed_rows(self):
        with self.assertRaises(RowFormatError):
            parse_row("a|b|c")
        fields = make_ticket_field_row().split("|")
        fields[3] = ""
        with self.assertRaises(RowFormatError):
            parse_row("|".join(fields))

    def test_query_skips_bad_row_and_resolves_relative_url(self):
        good = make_ticket_field_row()
        resp = make_response(json_body={
            "status": True,
            "data": {"result": ["broken|row", good], "c_url": "leftTicket/queryZ"},
        })
        sess = FakeQuerySession(resp)
        tickets, c_url = query(sess, "2099-01-02", "VNP", "AOH", QUERY_URL)
        self.assertEqual(len(tickets), 1)
        self.assertEqual(c_url, "leftTicket/queryZ")
        self.assertEqual(resolve_query_url(c_url), "https://kyfw.12306.cn/otn/leftTicket/queryZ")
        self.assertEqual(
            resolve_query_url("https://kyfw.12306.cn/otn/leftTicket/queryA"),
            "https://kyfw.12306.cn/otn/leftTicket/queryA",
        )

    def test_resolve_query_url_rejects_non_official_or_http_hosts(self):
        for bad in (
            "http://kyfw.12306.cn/otn/leftTicket/queryA",
            "https://evil.example.com/otn/leftTicket/queryA",
            "https://evil12306.cn/otn/leftTicket/queryA",
            "https://kyfw.12306.cn.evil.com/query",
        ):
            with self.assertRaises(ProtocolChanged):
                resolve_query_url(bad)

    def test_all_rows_bad_is_protocol_changed(self):
        resp = make_response(json_body={
            "status": True, "data": {"result": ["broken|row"], "c_url": ""},
        })
        with self.assertRaises(ProtocolChanged):
            query(FakeQuerySession(resp), "2099-01-02", "VNP", "AOH")

    def test_empty_data_is_rate_limited(self):
        resp = make_response(json_body={"status": True, "data": None})
        with self.assertRaises(RateLimited):
            query(FakeQuerySession(resp), "2099-01-02", "VNP", "AOH")

    def test_discover_query_path_supports_double_quotes(self):
        resp = make_response(
            text="<script>var CLeftTicketUrl = \"leftTicket/queryA\";</script>",
            headers={"Content-Type": "text/html"},
        )
        self.assertTrue(discover_query_path(FakeQuerySession(resp)).endswith("/leftTicket/queryA"))

    def test_discover_login_page_is_auth_expired(self):
        resp = make_response(
            text="<html><body>用户登录 <input type='password'></body></html>",
            headers={"Content-Type": "text/html"},
            url="https://kyfw.12306.cn/otn/resources/login.html",
        )
        with self.assertRaises(AuthExpired):
            discover_query_path(FakeQuerySession(resp))

    def test_pick_respects_train_order_seat_order_and_party_size(self):
        tickets = [
            {"train_code": "G1", "can_buy": "Y", "secret_str": "x",
             "seats": {"二等座": 5, "一等座": 2}},
            {"train_code": "G3", "can_buy": "Y", "secret_str": "y",
             "seats": {"二等座": 9, "一等座": 8}},
        ]
        hit, seat = pick(tickets, ["G3", "G1"], ["一等座", "二等座"], passenger_count=2)
        self.assertEqual((hit["train_code"], seat), ("G3", "一等座"))
        hit, seat = pick(tickets, ["G1", "G3"], ["一等座", "二等座"], passenger_count=3)
        self.assertEqual((hit["train_code"], seat), ("G1", "二等座"))
        hit, seat = pick(tickets, ["G1"], ["一等座"], passenger_count=3)
        self.assertIsNone(hit)

    def test_pick_skips_not_on_sale_and_missing_secret(self):
        tickets = [
            {"train_code": "G1", "can_buy": "N", "secret_str": "x",
             "seats": {"二等座": 5}},
            {"train_code": "G3", "can_buy": "Y", "secret_str": "",
             "seats": {"二等座": 5}},
        ]
        self.assertEqual(pick(tickets, [], ["二等座"]), (None, None))


if __name__ == "__main__":
    unittest.main()
