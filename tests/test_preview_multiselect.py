# -*- coding: utf-8 -*-
"""公开版可选票预览：直接点击任意间隔多选，未起售可预选。"""
import tkinter as tk
import unittest
from types import SimpleNamespace
import os
import tempfile
from unittest.mock import patch

# 测试隔离：单独运行本模块时 App() 也不能写真实用户的 cache/logs。
os.environ["TICKET12306_LOG_DIR"] = tempfile.mkdtemp(prefix="ticket12306_test_logs_")


def _tk_available():
    try:
        r = tk.Tk(); r.destroy(); return True
    except Exception:
        return False


@unittest.skipUnless(_tk_available(), "Tk display not available")
class PreviewMultiSelectTest(unittest.TestCase):
    def test_click_non_adjacent_and_apply_presale(self):
        import app as m
        from domain import TripTarget

        # 隔离本机 cache/accounts：避免真实已保存账号触发后台登录检查线程，
        # 导致 Tk 根窗口销毁时出现 Tcl_AsyncDelete（测试本身只验证预览弹窗）。
        with patch.object(m, "list_accounts", return_value=[]):
            app = m.App()
        try:
            app.update_idletasks()
            app._save_preferences = lambda: None
            app.date_var.set("2027-01-07")
            target = TripTarget("长沙", "邵阳", "CSQ", "SYQ", "2027-01-07")
            buy = {"train_code": "G1", "from_code": "CSQ", "to_code": "SYQ", "start_time": "08:00", "arrive_time": "09:00", "duration": "01:00", "seats": {"二等座": 5, "一等座": 2}}
            pre = {"train_code": "T1669", "from_code": "CSQ", "to_code": "SYQ", "start_time": "06:40", "arrive_time": "13:09", "duration": "06:29", "can_buy": "IS_TIME_NOT_BUY", "button_text": "15点45分起售"}
            dlg = m.PreviewDialog(
                app, [(buy, "二等座"), (buy, "一等座")], target,
                presale_items=[{"ticket": pre, "seats": ["二等座", "一等座"], "sale_time": "15:45"}],
            )
            try:
                dlg.update()
                self.assertEqual(len(dlg.entries), 4)
                def click(iid):
                    box = dlg.tree.bbox(iid)
                    self.assertTrue(box)
                    dlg._on_tree_click(SimpleNamespace(x=box[0] + 4, y=box[1] + 4, state=0))
                click("0"); click("2"); click("3")
                self.assertEqual(dlg._selected_iids, ["0", "2", "3"])
                click("2")
                self.assertEqual(dlg._selected_iids, ["0", "3"])
                click("2")
                dlg._apply_selected()
            finally:
                try:
                    dlg.destroy()
                except Exception:
                    pass
            self.assertEqual(app.trains_var.get(), "G1,T1669")
            self.assertEqual(app.selected_seats[:2], ["二等座", "一等座"])
            self.assertEqual(app.sale_cfg["sale_time"], "15:45")
        finally:
            try:
                for job in app.tk.call("after", "info"):
                    app.after_cancel(job)
            except Exception:
                pass
            app.destroy()


if __name__ == "__main__":
    unittest.main()
