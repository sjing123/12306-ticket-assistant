# -*- coding: utf-8 -*-
"""已保存账号一键扫码重新登录：账号栏提供快捷入口，不再弹窗重输账号名。"""
from __future__ import annotations

import os
import tempfile
import tkinter as tk
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

os.environ["TICKET12306_LOG_DIR"] = tempfile.mkdtemp(prefix="ticket12306_test_logs_")
os.environ["TICKET12306_TELEMETRY"] = "0"
os.environ["TICKET12306_SCENARIO_FILE"] = os.path.join(
    tempfile.mkdtemp(prefix="ticket12306_test_scen_"), "scenarios.json",
)


def _tk_available():
    try:
        root = tk.Tk()
        root.destroy()
        return True
    except Exception:
        return False


class QrReloginLogicTest(unittest.TestCase):
    def _fake_app(self):
        return SimpleNamespace(
            _is_busy=lambda: False,
            _qr_dialog=None,
            accounts=[("账号1", "cookie1"), ("账号2", "cookie2")],
            log=lambda message, account="": None,
        )

    def test_existing_account_uses_saved_name_without_prompt(self):
        from app import App as DesktopApp
        fake = self._fake_app()
        created = []

        class FakeQrDialog:
            def __init__(self, app, name):
                created.append((app, name))

        with patch("app_accounts_mixin.QrDialog", FakeQrDialog), \
                patch("app_accounts_mixin.simpledialog.askstring") as ask:
            DesktopApp.open_qr_dialog(fake, "账号1")
        ask.assert_not_called()
        self.assertEqual(created, [(fake, "账号1")])
        self.assertIsInstance(fake._qr_dialog, FakeQrDialog)

    def test_generic_new_account_entry_still_asks_for_name(self):
        from app import App as DesktopApp
        fake = self._fake_app()
        created = []

        class FakeQrDialog:
            def __init__(self, app, name):
                created.append((app, name))

        with patch("app_accounts_mixin.QrDialog", FakeQrDialog), \
                patch("app_accounts_mixin.simpledialog.askstring", return_value="新账号") as ask:
            DesktopApp.open_qr_dialog(fake)
        ask.assert_called_once()
        self.assertEqual(created, [(fake, "新账号")])

    def test_cancel_name_prompt_does_not_open_qr_dialog(self):
        from app import App as DesktopApp
        fake = self._fake_app()
        with patch("app_accounts_mixin.QrDialog") as qr_cls, \
                patch("app_accounts_mixin.simpledialog.askstring", return_value=None):
            DesktopApp.open_qr_dialog(fake)
        qr_cls.assert_not_called()
        self.assertIsNone(fake._qr_dialog)

    def test_existing_account_name_is_whitespace_trimmed(self):
        from app import App as DesktopApp
        fake = self._fake_app()
        created = []

        class FakeQrDialog:
            def __init__(self, app, name):
                created.append(name)

        with patch("app_accounts_mixin.QrDialog", FakeQrDialog), \
                patch("app_accounts_mixin.simpledialog.askstring") as ask:
            DesktopApp.open_qr_dialog(fake, "  账号1  ")
        ask.assert_not_called()
        self.assertEqual(created, ["账号1"])


@unittest.skipUnless(_tk_available(), "Tk display not available")
class QrReloginUiTest(unittest.TestCase):
    def test_accounts_tab_offers_per_account_qr_button(self):
        import app as app_module
        app = app_module.App()
        try:
            app.update_idletasks()
            app.accounts = [("账号1", "cookie1"), ("账号2", "cookie2")]
            app.account_cookies = {"账号1": "cookie1", "账号2": "cookie2"}
            app.account_status = {"账号1": "失效", "账号2": "有效"}
            app._show_page("accounts")
            app.update_idletasks()

            def walk(widget):
                out = []
                for child in widget.winfo_children():
                    out.append(child)
                    out.extend(walk(child))
                return out

            buttons = []
            bind_buttons = []
            for widget in walk(app.account_inner):
                try:
                    text = str(widget.cget("text"))
                except Exception:
                    continue
                if text in ("扫码登录", "重新登录"):
                    buttons.append((text, widget))
                elif text == "绑定当前行程":
                    bind_buttons.append(widget)
            self.assertEqual(sorted(text for text, _ in buttons), ["扫码登录", "重新登录"])
            # 扫码/重新登录按钮与「绑定当前行程」必须在同一个 actions 容器里，避免一高一低。
            self.assertEqual(len(bind_buttons), 2)
            qr_parents = {str(widget.master) for _text, widget in buttons}
            self.assertTrue(all(str(btn.master) in qr_parents for btn in bind_buttons))
            app.open_qr_dialog = MagicMock()
            by_text = {}
            for text, widget in buttons:
                widget.invoke()
                by_text[text] = widget
            self.assertEqual(sorted(call.args[0] for call in app.open_qr_dialog.call_args_list),
                             ["账号1", "账号2"])
            app.open_qr_dialog.reset_mock()
            by_text["重新登录"].invoke()
            self.assertEqual(app.open_qr_dialog.call_args.args, ("账号1",))
            by_text["扫码登录"].invoke()
            self.assertEqual(app.open_qr_dialog.call_args.args, ("账号2",))
        finally:
            try:
                for job in app.tk.call("after", "info"):
                    try:
                        app.after_cancel(job)
                    except Exception:
                        pass
            except Exception:
                pass
            app.destroy()


if __name__ == "__main__":
    unittest.main()
