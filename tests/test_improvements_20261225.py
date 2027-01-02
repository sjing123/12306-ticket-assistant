# -*- coding: utf-8 -*-
"""2026-12-25 六项改进：错误建议、运行历史、更新检查、保活开关/公开 profile、托盘回调。"""
from __future__ import annotations

import os
import tempfile
import unittest
from unittest.mock import patch

from domain import OUTCOME_AUTH, OUTCOME_ORDERED, RunOutcome


class ErrorGuidanceTest(unittest.TestCase):
    def test_common_failures_have_plain_language_next_steps(self):
        from error_guidance import suggest_next_step
        cases = [
            ("登录态已失效，请重新扫码登录", "登录态已失效"),
            ("429 Too Many Requests", "限流"),
            ("余票查询：收到 HTML 页面而不是业务 JSON", "验证"),
            ("账号联系人中没有乘车人：张三", "乘车人信息不匹配"),
            ("检测到重复乘车人/已有订单", "重复"),
            ("目标车次尚未起售", "还没起售"),
            ("当前无余票，仅候补候选", "没有直接余票"),
            ("Connection timed out", "网络请求失败"),
        ]
        for text, needle in cases:
            with self.subTest(text=text):
                self.assertIn(needle, suggest_next_step(text))
        self.assertIn("登录", suggest_next_step("", OUTCOME_AUTH))
        self.assertEqual(suggest_next_step("", OUTCOME_ORDERED), "")


class RunHistoryTest(unittest.TestCase):
    def test_history_is_trimmed_and_diagnostic_summary_is_desensitized(self):
        import run_history
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "run_history.json")
            summary = {
                "mode": "sale", "sale_at": "2026-12-25 15:15:00",
                "poll": {"rounds": 5, "queries": 7, "rate_limited": 0, "auth_failures": 0,
                         "other_errors": 0, "challenges": 0,
                         "session": {"total": 9, "status_200": 9, "status_429": 0, "errors": 0}},
                "order": {"hit_train": "G1", "would_hit": True, "attempts": 1, "outcome": "ordered",
                          "confirm_ms": 125, "wait_order_ms": 1000,
                          "order_id": "SECRET123", "account": "secret-account"},
                "last_eligible": 1, "last_waitlist": 0, "first_bookable_sale_offset_ms": 116548.4,
                "extra_probe_requests": 40, "total_requests": 99,
                "account_name": "secret-account", "passengers": ["张三"],
            }
            outcome = RunOutcome(OUTCOME_ORDERED, message="订单号 SECRET123 已生成")
            self.assertTrue(run_history.record_outcome(outcome, summary, path=path))
            with open(path, "r", encoding="utf-8") as fh:
                raw = fh.read()
            self.assertNotIn("SECRET123", raw)
            self.assertNotIn("secret-account", raw)
            self.assertNotIn("张三", raw)
            for minute in range(10):
                run_history.record_outcome(
                    RunOutcome(OUTCOME_ORDERED, message="ok %d" % minute),
                    {"mode": "sale", "order": {"hit_train": "G%d" % minute}}, path=path,
                )
            entries = run_history.load_history(path)
            self.assertEqual(len(entries), run_history.MAX_ENTRIES)
            self.assertEqual(entries[-1]["order"]["hit_train"], "G9")
            text = run_history.build_diagnostic_summary(entries)
            self.assertIn("脱敏诊断摘要", text)
            self.assertIn("G9", text)
            self.assertNotIn("SECRET123", text)
            self.assertNotIn("张三", text)

    def test_history_can_be_disabled_by_env(self):
        import run_history
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "h.json")
            with patch.dict(os.environ, {"TICKET12306_RUN_HISTORY": "0"}):
                self.assertFalse(run_history.record_outcome(RunOutcome(OUTCOME_ORDERED), {}, path=path))
            self.assertFalse(os.path.exists(path))


class UpdateCheckTest(unittest.TestCase):
    def test_version_parsing_and_update_messages(self):
        import update_check as uc
        self.assertEqual(uc.parse_version("v1.5.0"), (1, 5, 0))
        self.assertTrue(uc.is_newer("v1.6.0", "1.5.0"))
        self.assertFalse(uc.is_newer("v1.5.0", "1.5.0"))
        info = {"tag": "v1.6.0", "url": "https://example.test/release"}
        msg = uc.build_update_message(info, "1.5.0", is_public=True)
        self.assertIn("发现公开版新版本", msg)
        self.assertIn("https://example.test/release", msg)
        self.assertIn("已是最新", uc.build_update_message(info, "1.6.0", is_public=True))
        personal_msg = uc.build_update_message(info, "1.37.0", is_public=False)
        self.assertIn("个人版当前版本", personal_msg)
        self.assertIn("公开仓库最新版本", personal_msg)
        self.assertIn("检查新版本失败", uc.build_update_message(None, "1.5.0", is_public=True))

    def test_fetch_failure_returns_none(self):
        import update_check as uc
        with patch.object(uc, "_get_text", side_effect=RuntimeError("offline")), \
                patch.object(uc, "_get_json", side_effect=RuntimeError("offline")):
            self.assertIsNone(uc.fetch_latest_version())

    def test_raw_version_is_fast_primary_path(self):
        import update_check as uc
        with patch.object(uc, "_get_text", return_value="1.6.1\n") as get_text, \
                patch.object(uc, "_get_json", side_effect=AssertionError("API should not be called")):
            info = uc.fetch_latest_version(timeout=2.5)
        self.assertEqual(info["tag"], "v1.6.1")
        self.assertEqual(info["source"], "raw")
        self.assertEqual(get_text.call_args.kwargs.get("timeout"), 2.5)

    def test_fallbacks_also_read_main_version_not_old_release(self):
        import base64
        import update_check as uc
        with patch.object(uc, "_get_text", side_effect=[RuntimeError("raw blocked"), "1.6.2\n"]) as get_text, \
                patch.object(uc, "_get_json", side_effect=AssertionError("API should not be called")):
            info = uc.fetch_latest_version(timeout=2.5)
        self.assertEqual(info["tag"], "v1.6.2")
        self.assertEqual(info["source"], "cdn")
        self.assertEqual(get_text.call_count, 2)
        encoded = base64.b64encode(b"1.6.3\n").decode("ascii")
        with patch.object(uc, "_get_text", side_effect=RuntimeError("blocked")), \
                patch.object(uc, "_get_json", return_value={"content": encoded, "encoding": "base64"}) as get_json:
            info = uc.fetch_latest_version(timeout=2.5)
        self.assertEqual(info["tag"], "v1.6.3")
        self.assertEqual(info["source"], "github_api")
        self.assertIn("contents/VERSION?ref=main", get_json.call_args.args[0])

    def test_release_details_summary_and_sha256_in_update_message(self):
        from unittest.mock import patch
        import update_check as uc
        digest = "a" * 64
        api = {
            "body": "修复若干问题\n下载后请核对 SHA-256。",
            "published_at": "2026-12-31T00:00:00Z",
            "assets": [{
                "name": "12306-ticket-assistant-v1.7.0-portable.zip",
                "size": 100,
                "digest": "sha256:" + digest,
            }],
        }
        with patch.object(uc, "_get_json", return_value=api) as get_json:
            details = uc.fetch_release_details("v1.7.0", timeout=2.0)
        self.assertIn("修复若干问题", details["release_summary"])
        self.assertEqual(details["assets"][0]["sha256"], digest)
        self.assertIn("releases/tags/v1.7.0", get_json.call_args.args[0])
        info = {"tag": "v1.7.0", "url": "https://github.com/x", **details}
        msg = uc.build_update_message(info, "1.6.0", is_public=True)
        self.assertIn("更新摘要", msg)
        self.assertIn("SHA-256", msg)
        self.assertIn(digest, msg)
        self.assertIn("portable.zip", msg)


class ProfileAndPresaleTest(unittest.TestCase):
    def test_default_presale_keepalive_depends_on_profile(self):
        from profile_config import IS_PUBLIC
        from app_preferences import default_preferences, load_ui_preferences, save_ui_preferences
        prefs = default_preferences()
        self.assertEqual(prefs["presale_keepalive"], not IS_PUBLIC)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "ui_preferences.json")
            save_ui_preferences({"presale_keepalive": True}, path)
            self.assertTrue(load_ui_preferences(path)["presale_keepalive"])
            save_ui_preferences({"presale_keepalive": False}, path)
            self.assertFalse(load_ui_preferences(path)["presale_keepalive"])

    def test_presale_keepalive_toggle_helper(self):
        import app as app_module

        class FakeVar:
            def __init__(self, value):
                self.value = value

            def get(self):
                return self.value

        dummy = object.__new__(app_module.App)
        dummy.__dict__["presale_keepalive_var"] = FakeVar(False)
        self.assertFalse(app_module.App._presale_keepalive_enabled(dummy))
        dummy.__dict__["presale_keepalive_var"] = FakeVar(True)
        self.assertTrue(app_module.App._presale_keepalive_enabled(dummy))

    def test_public_profile_forces_telemetry_off(self):
        from profile_config import IS_PUBLIC
        import telemetry
        if not IS_PUBLIC:
            self.skipTest("仅公开 profile 强制关闭遥测")
        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, "telemetry")
            telemetry.configure_telemetry(target)
            self.assertIsNone(telemetry.get_telemetry())
            self.assertFalse(os.path.exists(target))


class TrayCallbacksTest(unittest.TestCase):
    def test_new_tray_callbacks_are_optional_and_forwarded(self):
        from tray_support import SystemTray
        events = []
        tray = SystemTray(
            on_show=lambda: events.append("show"), on_exit=lambda: events.append("exit"),
            on_restart=lambda: events.append("restart"),
            on_check_update=lambda: events.append("update"),
        )
        tray._handle_show()
        tray._handle_check_update()
        tray._handle_restart()
        tray._handle_exit()
        self.assertEqual(events, ["show", "update", "restart", "exit"])
        legacy = SystemTray(on_show=lambda: None, on_exit=lambda: None)
        legacy._handle_show()
        legacy._handle_exit()
        self.assertIsNone(legacy._on_restart)


class MinimizedCloseTest(unittest.TestCase):
    def test_close_restores_minimized_window_before_confirmation(self):
        import app as app_module
        dummy = object.__new__(app_module.App)
        state = {"value": "iconic"}
        events = []
        dummy.__dict__.update({
            "_tray_exit_requested": False, "_force_exit": False, "_competition": None,
            "_checking_login": False, "_previewing": False,
        })

        def deiconify():
            events.append("deiconify")
            state["value"] = "normal"

        def state_method(value=None):
            if value is not None:
                state["value"] = value
            return state["value"]

        dummy.deiconify = deiconify
        dummy.state = state_method
        dummy.update_idletasks = lambda: events.append("update_idletasks")
        dummy.lift = lambda: events.append("lift")
        dummy._ensure_tray = lambda: object()
        dummy._shutdown = lambda: events.append("shutdown")

        def fake_ask(app_obj, *, tray_available=True):
            events.append(("ask:" + str(app_obj.state())))
            return "exit"

        with patch.object(app_module, "ask_close_action", side_effect=fake_ask):
            app_module.App._on_close(dummy)
        self.assertEqual(events[0], "deiconify")
        self.assertIn("ask:normal", events)
        self.assertIn("shutdown", events)

    def test_close_confirm_dialog_is_visible_and_returns_without_hanging(self):
        import time
        import tkinter as tk
        try:
            root = tk.Tk()
        except Exception:
            self.skipTest("Tk display not available")
        root.withdraw()
        from close_confirm import CloseConfirmDialog, ask_close_action
        seen = {}

        def interact():
            for widget in root.winfo_children():
                if isinstance(widget, CloseConfirmDialog):
                    seen["viewable"] = bool(widget.winfo_viewable())
                    seen["topmost"] = bool(widget.attributes("-topmost"))
                    widget.action_buttons["cancel"].invoke()
                    return
            root.after(30, interact)

        try:
            root.after(120, interact)
            started = time.monotonic()
            result = ask_close_action(root, tray_available=True)
            elapsed = time.monotonic() - started
            self.assertEqual(result, "cancel")
            self.assertTrue(seen.get("viewable"), "关闭确认框必须可见，不能卡在 wait_visibility")
            self.assertLess(elapsed, 3.0)
        finally:
            try:
                root.destroy()
            except Exception:
                pass

    def test_close_confirm_visible_after_restoring_iconic_parent(self):
        """回归：Windows 下父窗口从最小化还原后，transient 确认框会被 Tk 留在 withdrawn。"""
        import time
        import tkinter as tk
        try:
            root = tk.Tk()
        except Exception:
            self.skipTest("Tk display not available")
        try:
            root.update()
            root.iconify()
            root.update()
            root.deiconify()
            root.update_idletasks()
            from close_confirm import CloseConfirmDialog, ask_close_action
            seen = {}

            def interact():
                for widget in root.winfo_children():
                    if isinstance(widget, CloseConfirmDialog):
                        seen["state"] = widget.state()
                        seen["viewable"] = bool(widget.winfo_viewable())
                        widget.action_buttons["cancel"].invoke()
                        return
                root.after(30, interact)

            root.after(120, interact)
            started = time.monotonic()
            result = ask_close_action(root, tray_available=True)
            elapsed = time.monotonic() - started
            self.assertEqual(result, "cancel")
            self.assertEqual(seen.get("state"), "normal")
            self.assertTrue(seen.get("viewable"), "最小化还原后的关闭确认框必须可见")
            self.assertLess(elapsed, 3.0)
        finally:
            try:
                root.destroy()
            except Exception:
                pass


if __name__ == "__main__":
    unittest.main()
