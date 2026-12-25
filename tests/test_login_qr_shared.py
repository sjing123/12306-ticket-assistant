# -*- coding: utf-8 -*-
"""共享 login_qr：uamtk 刷新票据、新 Cookie 返回（公开版不启用登录保活，但 verify_cookie 行为与个人版一致）。"""
from __future__ import annotations

import unittest
from unittest.mock import patch

import login_qr
from login_qr import AUTH_STATIC_URL, CLIENT_URL, verify_cookie
from tests.helpers import make_response


class _FakeSession:
    def __init__(self, cookie, *, refresh_ok=True, already_valid=False):
        self.cookie = cookie
        self.refresh_ok = refresh_ok
        self.refreshed = bool(already_valid)
        self.calls = []
        self.closed = False

    def bootstrap(self):
        self.calls.append("bootstrap")

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs.get("data")))
        if url == AUTH_STATIC_URL:
            return make_response(json_body={
                "result_code": "0" if self.refresh_ok else "1",
                "newapptk": "newtk" if self.refresh_ok else "",
            })
        if url == CLIENT_URL:
            self.refreshed = bool(self.refresh_ok)
            return make_response(json_body={"result_code": "0" if self.refresh_ok else "1"})
        if url == login_qr.PASSENGER_API:
            if not self.refreshed:
                return make_response(
                    text="<html>请登录</html>", headers={"Content-Type": "text/html"},
                )
            return make_response(json_body={
                "status": True, "data": {"datas": [{"passenger_name": "张三"}]},
            })
        raise AssertionError("unexpected url: %s" % url)

    def cookie_header(self):
        if self.refreshed:
            return "JSESSIONID=new-session; tk=newtk"
        return self.cookie

    def close(self):
        self.closed = True


class VerifyCookieRefreshTest(unittest.TestCase):
    def test_expired_ticket_is_refreshed_and_new_cookie_returned(self):
        fake = _FakeSession("JSESSIONID=old; tk=old", refresh_ok=True)
        with patch.object(login_qr, "RailSession", return_value=fake):
            logged, names, refreshed = verify_cookie(
                "JSESSIONID=old; tk=old", return_cookie=True,
            )
        self.assertTrue(logged)
        self.assertEqual(names, ["张三"])
        self.assertEqual(refreshed, "JSESSIONID=new-session; tk=newtk")
        self.assertTrue(fake.closed)
        called_urls = [item[0] for item in fake.calls if isinstance(item, tuple)]
        self.assertIn(AUTH_STATIC_URL, called_urls)
        self.assertIn(CLIENT_URL, called_urls)
        self.assertEqual(called_urls.count(login_qr.PASSENGER_API), 2)

    def test_default_call_still_returns_two_tuple(self):
        fake = _FakeSession("JSESSIONID=old; tk=old", already_valid=True)
        with patch.object(login_qr, "RailSession", return_value=fake):
            result = verify_cookie("JSESSIONID=old; tk=old")
        self.assertEqual(result, (True, ["张三"]))
        self.assertTrue(fake.closed)

    def test_refresh_failure_returns_invalid_with_original_cookie(self):
        fake = _FakeSession("JSESSIONID=old; tk=old", refresh_ok=False)
        with patch.object(login_qr, "RailSession", return_value=fake):
            logged, names, refreshed = verify_cookie(
                "JSESSIONID=old; tk=old", return_cookie=True,
            )
        self.assertFalse(logged)
        self.assertEqual(names, [])
        self.assertEqual(refreshed, "JSESSIONID=old; tk=old")
        self.assertTrue(fake.closed)
