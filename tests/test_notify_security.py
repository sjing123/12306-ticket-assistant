# -*- coding: utf-8 -*-
import os
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from check_cookie import load_cookie, mask, parse_cookie
from credentials import DPAPI_PREFIX, list_accounts, save_account_cookie
from domain import AccountConfig, NotifyConfig
from errors import ConfigError
from logging_utils import redact_text
from main import resolve_cli_accounts
from notify import AsyncNotifier, send_all_sync


class RedactionTest(unittest.TestCase):
    def test_cookie_and_query_secrets_removed(self):
        raw = "JSESSIONID=SECRET123; tk=TOK456; webhook?key=WECOM789"
        cleaned = redact_text(raw)
        for secret in ("SECRET123", "TOK456", "WECOM789"):
            self.assertNotIn(secret, cleaned)

    def test_serverchan_and_bark_paths_removed(self):
        raw = (
            "https://sctapi.ftqq.com/SCT_SECRET.send "
            "https://api.day.app/BARK_SECRET_KEY/title/body"
        )
        cleaned = redact_text(raw)
        self.assertNotIn("SCT_SECRET", cleaned)
        self.assertNotIn("BARK_SECRET_KEY", cleaned)
        self.assertIn("sctapi.ftqq.com/***.send", cleaned)


class AsyncNotifierTest(unittest.TestCase):
    def test_send_does_not_block_on_slow_provider(self):
        started = threading.Event()
        release = threading.Event()
        sent = []

        def slow_sender(title, text):
            started.set()
            release.wait(2)
            sent.append((title, text))

        notifier = AsyncNotifier(sender=slow_sender)
        begin = time.monotonic()
        self.assertTrue(notifier.send("测试", "正文"))
        elapsed = time.monotonic() - begin
        self.assertLess(elapsed, 0.2)
        self.assertTrue(started.wait(1))
        # 发送中的消息仍在 pending，重复提醒不会塞入第二个任务。
        self.assertTrue(notifier.send("测试", "正文"))
        release.set()
        notifier.close(wait=True, timeout=2)
        self.assertEqual(sent, [("测试", "正文")])
        self.assertEqual(notifier.pending_count(), 0)

    def test_disabled_notifier_has_no_thread_and_returns_false(self):
        notifier = AsyncNotifier(NotifyConfig())
        self.assertFalse(notifier.send("a", "b"))
        notifier.close(wait=True)

    def test_sync_fanout_isolates_channel_failures(self):
        cfg = NotifyConfig("https://example.invalid/wecom", "KEY", "https://example.invalid/bark")
        calls = []

        def fake_wecom(webhook, text):
            calls.append("wecom")
            raise RuntimeError("https://example.invalid/wecom?key=SECRET")

        def fake_serverchan(key, title, text):
            calls.append("serverchan")

        def fake_bark(url, title, text):
            calls.append("bark")

        with patch("ticket_core.notify.wecom", side_effect=fake_wecom), \
                patch("ticket_core.notify.serverchan", side_effect=fake_serverchan), \
                patch("ticket_core.notify.bark", side_effect=fake_bark):
            failures = send_all_sync(cfg, "标题", "正文")
        self.assertEqual(calls, ["wecom", "serverchan", "bark"])
        self.assertEqual(failures, ["企业微信"])


class CredentialLoadingTest(unittest.TestCase):
    def test_explicit_missing_file_never_falls_back(self):
        args = SimpleNamespace(file="Z:/definitely/missing/cookie.txt", stdin=False,
                               account="", config="missing.yaml")
        with self.assertRaises(ConfigError):
            load_cookie(args)

    def test_inline_config_cookie_has_priority(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = os.path.join(directory, "config.yaml")
            with open(cfg, "w", encoding="utf-8") as fh:
                fh.write("accounts:\n  - name: main\n    cookie: INLINE_VALUE\n")
            args = SimpleNamespace(file="", stdin=False, account="", config=cfg)
            with patch("check_cookie.list_accounts", return_value=[("main", "STORED_VALUE")]):
                cookie, source = load_cookie(args)
            self.assertEqual(cookie, "INLINE_VALUE")
            self.assertIn("内联", source)

    def test_parse_cookie_and_mask(self):
        jar = parse_cookie("JSESSIONID=abc=def; tk=1234567890")
        self.assertEqual(jar["JSESSIONID"], "abc=def")
        self.assertNotIn("1234567890", mask("1234567890"))

    def test_cli_account_resolution_falls_back_to_legacy(self):
        class Cfg:
            accounts = (AccountConfig("main", ""),)

        resolved = resolve_cli_accounts(Cfg(), [("默认", "legacy-cookie")])
        self.assertEqual(len(resolved), 1)
        self.assertEqual(resolved[0].cookie, "legacy-cookie")
        Cfg.accounts = ()
        all_stored = resolve_cli_accounts(Cfg(), [("a", "1"), ("b", "2")])
        self.assertEqual([item.name for item in all_stored], ["a", "b"])
        with self.assertRaises(ConfigError):
            resolve_cli_accounts(Cfg(), [("a", "1")], ["missing"])

    def test_save_account_cookie_is_read_back_without_partial_file(self):
        with tempfile.TemporaryDirectory() as directory:
            accounts_dir = os.path.join(directory, "accounts")
            legacy = os.path.join(directory, "cookie.txt")
            with patch("ticket_core.credentials.ACCOUNTS_DIR", accounts_dir), \
                    patch("ticket_core.credentials.LEGACY_COOKIE", legacy):
                path = save_account_cookie("测试/账号", "abc=1")
                self.assertEqual(os.path.basename(path), "测试账号.txt")
                self.assertEqual(list_accounts(), [("测试账号", "abc=1")])
                if os.name == "nt":
                    stored_text = open(path, "r", encoding="utf-8").read()
                    self.assertTrue(stored_text.startswith(DPAPI_PREFIX))
                    self.assertNotIn("abc=1", stored_text)
                # 旧版明文账号文件继续兼容读取。
                with open(os.path.join(accounts_dir, "旧账号.txt"), "w", encoding="utf-8") as fh:
                    fh.write("JSESSIONID=legacy; tk=plain")
                self.assertIn(("旧账号", "JSESSIONID=legacy; tk=plain"), list_accounts())


if __name__ == "__main__":
    unittest.main()
