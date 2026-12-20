# -*- coding: utf-8 -*-
"""账号隔离：同一 12306 账号只能绑定一个本地账号，同一本地账号不能改绑。"""
from __future__ import annotations

import os
import tempfile
import unittest
from unittest.mock import patch

import credentials
import login_qr
from credentials import (
    account_path, identity_path, list_accounts, make_account_identity,
    quarantine_duplicate_accounts, read_account_identity, save_account_cookie,
    save_account_identity,
)
from errors import (
    AccountBindingError, AccountSlotMismatchError, DuplicateAccountError,
    ProtocolChanged,
)


class AccountIsolationTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.accounts_dir = os.path.join(self._tmp.name, "accounts")
        self.legacy_cookie = os.path.join(self._tmp.name, "cookie.txt")
        self.patches = [
            patch("ticket_core.credentials.ACCOUNTS_DIR", self.accounts_dir),
            patch("ticket_core.credentials.LEGACY_COOKIE", self.legacy_cookie),
        ]
        for item in self.patches:
            item.start()

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self._tmp.cleanup()

    def test_identity_metadata_roundtrip_and_not_raw_user_id(self):
        identity = make_account_identity("23500113071929")
        save_account_identity("账号A", identity)
        self.assertEqual(read_account_identity("账号A"), identity)
        with open(identity_path("账号A"), "r", encoding="utf-8") as fh:
            raw = fh.read()
        self.assertNotIn("23500113071929", raw)
        self.assertNotIn("JSESSIONID", raw)
        self.assertEqual(len(identity["account_key"]), 64)

    def test_same_12306_account_cannot_register_second_local_name(self):
        identity = make_account_identity("user-1")
        with patch("login_qr.identify_cookie", return_value=None):
            first = login_qr.save_logged_in_account("账号1", "JSESSIONID=one", identity)
            with self.assertRaises(DuplicateAccountError) as ctx:
                login_qr.save_logged_in_account("账号2", "JSESSIONID=two", identity)
        self.assertEqual(ctx.exception.existing_name, "账号1")
        self.assertEqual(ctx.exception.requested_name, "账号2")
        self.assertIn("账号1", str(ctx.exception))
        self.assertEqual(list_accounts(), [("账号1", "JSESSIONID=one")])
        self.assertEqual(first, account_path("账号1"))
        self.assertFalse(os.path.exists(account_path("账号2")))

    def test_same_name_refresh_keeps_one_account_and_updates_cookie(self):
        identity = make_account_identity("user-1")
        login_qr.save_logged_in_account("账号1", "JSESSIONID=old", identity)
        login_qr.save_logged_in_account("账号1", "JSESSIONID=new", identity)
        self.assertEqual(list_accounts(), [("账号1", "JSESSIONID=new")])
        self.assertEqual(read_account_identity("账号1"), identity)

    def test_existing_local_name_cannot_switch_to_another_12306_account(self):
        identity_a = make_account_identity("user-a")
        identity_b = make_account_identity("user-b")
        login_qr.save_logged_in_account("账号1", "JSESSIONID=a", identity_a)
        with self.assertRaises(AccountSlotMismatchError) as ctx:
            login_qr.save_logged_in_account("账号1", "JSESSIONID=b", identity_b)
        self.assertEqual(ctx.exception.account_name, "账号1")
        self.assertEqual(list_accounts(), [("账号1", "JSESSIONID=a")])
        self.assertEqual(read_account_identity("账号1"), identity_a)

    def test_legacy_valid_account_is_resolved_and_blocks_duplicate_name(self):
        identity = make_account_identity("user-legacy")
        save_account_cookie("旧账号", "JSESSIONID=legacy")
        with patch("login_qr.identify_cookie", return_value=identity) as identify:
            with self.assertRaises(DuplicateAccountError) as ctx:
                login_qr.save_logged_in_account("新账号", "JSESSIONID=new", identity)
        self.assertEqual(ctx.exception.existing_name, "旧账号")
        identify.assert_called_once_with("JSESSIONID=legacy")
        self.assertEqual(read_account_identity("旧账号"), identity)
        self.assertEqual(list_accounts(), [("旧账号", "JSESSIONID=legacy")])
        self.assertFalse(os.path.exists(account_path("新账号")))

    def test_expired_unidentified_legacy_account_does_not_allow_wrong_identity(self):
        save_account_cookie("旧失效账号", "JSESSIONID=expired")
        identity = make_account_identity("user-new")
        with patch("login_qr.identify_cookie", return_value=None):
            login_qr.save_logged_in_account("新账号", "JSESSIONID=new", identity)
        # 旧版无身份且已失效的缓存已归档，不会再被当作独立账号使用。
        self.assertEqual(read_account_identity("新账号"), identity)
        self.assertEqual(list_accounts(), [("新账号", "JSESSIONID=new")])
        archived_root = os.path.join(self.accounts_dir, "_archived")
        backup_files = []
        for root, _, files in os.walk(archived_root):
            backup_files.extend(os.path.join(root, name) for name in files)
        self.assertTrue(any(path.endswith("旧失效账号.txt") for path in backup_files))

    def test_missing_identity_is_not_saved(self):
        with self.assertRaises(AccountBindingError):
            login_qr.save_logged_in_account("账号1", "JSESSIONID=abc", None)
        self.assertEqual(list_accounts(), [])
        self.assertFalse(os.path.exists(account_path("账号1")))

    def test_quarantine_keeps_only_one_duplicate_and_backs_up_the_rest(self):
        identity = make_account_identity("same-user")
        save_account_cookie("旧重复", "JSESSIONID=old", identity=identity)
        save_account_cookie("新有效", "JSESSIONID=new", identity=identity)
        archived = quarantine_duplicate_accounts(valid_names={"新有效"})
        self.assertEqual(len(archived), 1)
        duplicate_name, kept_name, backup_dir = archived[0]
        self.assertEqual(duplicate_name, "旧重复")
        self.assertEqual(kept_name, "新有效")
        self.assertEqual(list_accounts(), [("新有效", "JSESSIONID=new")])
        self.assertFalse(os.path.exists(account_path("旧重复")))
        self.assertFalse(os.path.exists(identity_path("旧重复")))
        self.assertTrue(os.path.isfile(os.path.join(backup_dir, "旧重复.txt")))
        self.assertTrue(os.path.isfile(os.path.join(backup_dir, "旧重复.identity.json")))

    def test_different_identities_are_not_quarantined(self):
        save_account_cookie("甲", "JSESSIONID=a", identity=make_account_identity("user-a"))
        save_account_cookie("乙", "JSESSIONID=b", identity=make_account_identity("user-b"))
        self.assertEqual(quarantine_duplicate_accounts(valid_names={"甲", "乙"}), [])
        self.assertEqual([name for name, _ in list_accounts()], ["乙", "甲"])

    def test_account_info_api_extracts_unique_user_id(self):
        class FakeSession:
            def get(self, url, priority="background"):
                self.url = url
                return object()

        sess = FakeSession()
        body = {"status": True, "data": {"userDTO": {"user_id": "123456789"}}}
        with patch("login_qr.read_json", return_value=body):
            identity = login_qr._fetch_account_identity(sess)
        self.assertEqual(sess.url, login_qr.ACCOUNT_INFO_API)
        self.assertEqual(identity, make_account_identity("123456789"))

        with patch("login_qr.read_json", return_value={"status": True, "data": {"userDTO": {}}}):
            with self.assertRaises(ProtocolChanged):
                login_qr._fetch_account_identity(sess)


if __name__ == "__main__":
    unittest.main()
