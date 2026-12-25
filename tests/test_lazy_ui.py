# -*- coding: utf-8 -*-
"""懒加载页面回归：启动只建 trip，但后台/启动操作不能因缺控件报错。"""
from __future__ import annotations

import tkinter as tk
import unittest
import os
import tempfile

# 测试隔离：App() 的日志和遥测绝不能写入真实用户的 cache/logs 或 telemetry。
os.environ["TICKET12306_LOG_DIR"] = tempfile.mkdtemp(prefix="ticket12306_test_logs_")
os.environ["TICKET12306_TELEMETRY"] = "0"


def _tk_available() -> bool:
    try:
        root = tk.Tk()
        root.destroy()
        return True
    except Exception:
        return False


@unittest.skipUnless(_tk_available(), "Tk display not available")
class LazyUiTest(unittest.TestCase):
    def test_startup_only_trip_and_observe_task_builds_tasks(self):
        import app as app_module

        app = app_module.App()
        try:
            app.update_idletasks()
            self.assertEqual(app._built_pages, {"trip"})
            app._reset_task_rows([])
            self.assertIn("tasks", app._built_pages)
            self.assertTrue(hasattr(app, "task_tree"))
            self.assertIsNotNone(app.task_tree)
        finally:
            app.destroy()

    def test_contacts_saved_before_people_built_are_restored(self):
        import app as app_module

        app = app_module.App()
        try:
            app.update_idletasks()
            app._render_contacts(["张三"])
            self.assertNotIn("people", app._built_pages)
            app._show_page("people")
            self.assertIn("people", app._built_pages)
            self.assertEqual(list(app.contact_vars.keys()), ["张三"])
        finally:
            app.destroy()

    def test_preview_timeout_unlocks_and_ignores_stale_result(self):
        import app as app_module

        app = app_module.App()
        try:
            app.update_idletasks()
            app._previewing = True
            app._preview_generation = 5
            app._preview_timeout()
            self.assertFalse(app._previewing)
            self.assertEqual(app._preview_generation, 6)
            before = app.state_var.get()
            app._on_preview_done(([], "旧结果", None, {}, [], 5))
            self.assertEqual(app.state_var.get(), before)
        finally:
            app.destroy()

    def test_async_watchdogs_reset_busy_flags(self):
        import app as app_module

        app = app_module.App()
        try:
            app._checking_login = True
            app._login_check_generation = 3
            app._login_check_timeout()
            self.assertFalse(app._checking_login)
            self.assertEqual(app._login_check_generation, 4)
            app._keepalive_running = True
            app._keepalive_generation = 2
            app._keepalive_timeout()
            self.assertFalse(app._keepalive_running)
            self.assertEqual(app._keepalive_generation, 3)
        finally:
            app.destroy()

    def test_preview_multi_select_applies_candidates_and_presale(self):
        import app as app_module
        from domain import TripTarget
        from ui_dialogs import PreviewDialog

        app = app_module.App()
        try:
            app.update_idletasks()
            app._save_preferences = lambda: None
            app.date_var.set("2027-01-07")
            target = TripTarget("长沙", "邵阳", "CSQ", "SYQ", "2027-01-07")
            buy = {"train_code": "G1", "from_code": "CSQ", "to_code": "SYQ", "_route_label": "长沙南→邵阳", "start_time": "08:00", "arrive_time": "09:00", "duration": "01:00", "seats": {"二等座": 5, "一等座": 2}}
            wait = dict(buy, train_code="K1", seats={"二等座": 0})
            pre = {"train_code": "T1669", "from_code": "CSQ", "to_code": "SYQ", "start_time": "06:40", "arrive_time": "13:09", "duration": "06:29", "can_buy": "IS_TIME_NOT_BUY", "button_text": "15点45分起售"}
            dlg = PreviewDialog(
                app,
                [(buy, "二等座"), (buy, "一等座")],
                target,
                waitlist_items=[(wait, "二等座")],
                presale_items=[{"ticket": pre, "seats": ["二等座", "一等座"], "sale_time": "15:45"}],
            )
            try:
                app.update_idletasks()
                dlg.update()
                self.assertEqual(str(dlg.tree.cget("selectmode")), "extended")
                self.assertEqual(len(dlg.entries), 5)
                from types import SimpleNamespace
                def click(iid):
                    box = dlg.tree.bbox(iid)
                    self.assertTrue(box, "row not visible: " + iid)
                    dlg._on_tree_click(SimpleNamespace(x=box[0] + 4, y=box[1] + 4, state=0))
                # 任意间隔多选：0、2、4，不按 Ctrl/Shift
                click("0")
                click("2")
                click("4")
                self.assertEqual(list(dlg.tree.selection()), ["0", "2", "4"])
                # 再点已选中的行取消，再点一次恢复
                click("2")
                self.assertEqual(list(dlg.tree.selection()), ["0", "4"])
                click("2")
                self.assertEqual(list(dlg.tree.selection()), ["0", "2", "4"])
                self.assertEqual(dlg._selected_iids, ["0", "4", "2"])
                dlg._apply_selected()
            finally:
                try:
                    dlg.destroy()
                except Exception:
                    pass
            self.assertEqual(app.trains_var.get(), "G1,T1669,K1")
            self.assertEqual(app.selected_seats[:2], ["二等座", "一等座"])
            self.assertEqual(app.sale_cfg["sale_time"], "15:45")
            self.assertEqual(app.sale_cfg["sale_date"], "2027-01-07")
            self.assertIn("已应用 3 个预选组合", app.state_var.get())
        finally:
            app.destroy()

    def test_preview_with_only_presale_opens_selectable_dialog(self):
        import app as app_module
        from domain import TripTarget

        app = app_module.App()
        try:
            app.update_idletasks()
            app._save_preferences = lambda: None
            app._preview_generation = 7
            target = TripTarget("长沙", "邵阳", "CSQ", "SYQ", "2027-01-07")
            pre = {
                "train_code": "T1669", "from_code": "CSQ", "to_code": "SYQ",
                "start_time": "06:40", "arrive_time": "13:09", "duration": "06:29",
                "can_buy": "IS_TIME_NOT_BUY", "button_text": "15点45分起售",
            }
            report = {
                "presale": [{"ticket": pre, "seats": ["二等座", "一等座"], "sale_time": "15:45"}],
                "removed": {}, "time_windows": {}, "time_mode": "exact",
            }
            app._on_preview_done(([], None, target, report, [], 7))
            self.assertIsNotNone(app._preview_dialog)
            dlg = app._preview_dialog
            try:
                kinds = [entry["kind"] for entry in dlg.entries]
                self.assertEqual(kinds, ["未起售", "未起售"])
                dlg.tree.selection_set(("0", "1"))
                dlg._apply_selected()
            finally:
                try:
                    dlg.destroy()
                except Exception:
                    pass
            self.assertEqual(app.trains_var.get(), "T1669")
            self.assertEqual(app.selected_seats[0], "二等座")
            self.assertEqual(app.sale_cfg["sale_time"], "15:45")
        finally:
            app.destroy()


if __name__ == "__main__":
    unittest.main()
