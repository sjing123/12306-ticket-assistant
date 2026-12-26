# -*- coding: utf-8 -*-
"""场景方案库 / 预约自动待命 / 系统托盘回归。"""
from __future__ import annotations

import os
import tempfile
import tkinter as tk
import unittest
from unittest.mock import MagicMock, patch

os.environ["TICKET12306_LOG_DIR"] = tempfile.mkdtemp(prefix="ticket12306_test_logs_")
os.environ["TICKET12306_TELEMETRY"] = "0"
os.environ["TICKET12306_SCENARIO_FILE"] = os.path.join(
    tempfile.mkdtemp(prefix="ticket12306_test_scen_"), "scenarios.json",
)

from scenario_store import (  # noqa: E402
    load_scenarios, make_scenario, save_scenarios, scenario_sale_datetime,
    scenario_sale_key, validate_schedule,
)


def _tk_available():
    try:
        root = tk.Tk()
        root.destroy()
        return True
    except Exception:
        return False


def _cleanup(app):
    try:
        for job in app.tk.call("after", "info"):
            try:
                app.after_cancel(job)
            except Exception:
                pass
    except Exception:
        pass
    app.destroy()


class ScenarioStoreTest(unittest.TestCase):
    def test_make_and_sale_datetime_and_roundtrip(self):
        snapshot = {
            "from_station": "张家界", "to_station": "长沙", "train_date": "2027-01-07",
            "trains": "T3647", "seats": ["一等座"], "account_targets": {"x": {}},
        }
        record = make_scenario(
            "回家", snapshot, sale_date="", sale_time="15:45", presale_days=15,
            auto_start=True, lead_minutes=5, auto_mode="sale",
        )
        self.assertEqual(record["name"], "回家")
        self.assertNotIn("account_targets", record["snapshot"])
        self.assertEqual(record["sale_time"], "15:45")
        self.assertTrue(record["auto_start"])
        self.assertEqual(record["lead_minutes"], 5)
        # 留空开售日期：按乘车日期 - (预售期-1) 天推算。
        sale_dt = scenario_sale_datetime(record)
        self.assertEqual(sale_dt.strftime("%Y-%m-%d %H:%M"), "2026-12-24 15:45")
        self.assertEqual(scenario_sale_key(record), "2026-12-24 15:45:00")
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "scenarios.json")
            save_scenarios({"回家": record}, path)
            loaded = load_scenarios(path)
        self.assertIn("回家", loaded)
        self.assertEqual(loaded["回家"]["snapshot"]["from_station"], "张家界")
        self.assertEqual(loaded["回家"]["sale_time"], "15:45")
        self.assertEqual(loaded["回家"]["lead_minutes"], 5)
        self.assertTrue(loaded["回家"]["auto_start"])

    def test_validation_and_corrupt_file(self):
        with self.assertRaises(ValueError):
            validate_schedule("2027/01/07", "15:45", 3)
        with self.assertRaises(ValueError):
            validate_schedule("", "25:99", 3)
        with self.assertRaises(ValueError):
            validate_schedule("", "15:45", 0)
        with self.assertRaises(ValueError):
            make_scenario("", {}, sale_time="15:45")
        with self.assertRaises(ValueError):
            make_scenario("x", {}, auto_mode="bad")
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "bad.json")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("{not json")
            self.assertEqual(load_scenarios(path), {})


@unittest.skipUnless(_tk_available(), "Tk display not available")
class ScenarioAppTest(unittest.TestCase):
    def test_save_load_delete_scenario_restores_trip_and_sale_settings(self):
        import app as app_module
        app = app_module.App()
        try:
            app.from_var.set("张家界")
            app.to_var.set("长沙")
            app.date_var.set("2027-01-07")
            app.trains_var.set("T3647")
            app.selected_seats = ["一等座"]
            app.contact_vars = {"张三": tk.BooleanVar(value=True)}
            app.contact_ticket_vars = {"张三": tk.StringVar(value="成人票")}
            record = app.save_scenario(
                "回家", sale_date="2027-01-06", sale_time="16:30",
                lead_minutes=3, auto_start=True, auto_mode="sale",
            )
            self.assertEqual(record["name"], "回家")
            self.assertTrue(os.path.exists(os.environ["TICKET12306_SCENARIO_FILE"]))
            app.from_var.set("北京南")
            app.to_var.set("上海虹桥")
            app.date_var.set("2027-02-01")
            app.trains_var.set("")
            app.selected_seats = ["二等座"]
            self.assertTrue(app.load_scenario("回家"))
            self.assertEqual(app.from_var.get(), "张家界")
            self.assertEqual(app.to_var.get(), "长沙")
            self.assertEqual(app.date_var.get(), "2027-01-07")
            self.assertEqual(app.trains_var.get(), "T3647")
            self.assertEqual(app.selected_seats, ["一等座"])
            self.assertEqual(app.sale_cfg["sale_time"], "16:30")
            self.assertEqual(app.sale_cfg["sale_date"], "2027-01-06")
            self.assertIn("已载入方案「回家」", app.state_var.get())
            self.assertTrue(app.delete_scenario("回家"))
            self.assertNotIn("回家", app.scenarios)
            self.assertNotIn("回家", load_scenarios())
        finally:
            _cleanup(app)

    def _scheduled_app(self, auto_mode="sale"):
        import app as app_module
        app = app_module.App()
        snapshot = app._preference_snapshot(include_bindings=False)
        snapshot.update({
            "from_station": "长沙", "to_station": "邵阳", "train_date": "2027-01-07",
            "trains": "G1", "seats": ["一等座"],
        })
        record = make_scenario(
            "返校", snapshot, sale_date="2026-12-25", sale_time="10:00",
            lead_minutes=3, auto_start=True, auto_mode=auto_mode,
        )
        app.scenarios = {"返校": record}
        app._save_preferences = MagicMock()
        app._chosen_accounts = lambda: [("账号A", "cookie")]
        app.account_status = {"账号A": "未检查"}
        app.account_contacts = {}
        app.check_login = MagicMock()
        app.log = MagicMock()

        def fake_start(mode):
            app._running = True
            app._run_mode = mode
            app._competition = MagicMock()

        app.start = MagicMock(side_effect=fake_start)
        return app, record

    def test_scheduler_waits_for_login_then_triggers_once(self):
        app, record = self._scheduled_app("sale")
        try:
            sale_dt = scenario_sale_datetime(record)
            epoch = sale_dt.timestamp()
            sale_key = scenario_sale_key(record)
            # 还没到提前量：不载入、不启动。
            self.assertIsNone(app._run_scheduled_scenarios(now=epoch - 240))
            app.start.assert_not_called()
            # 进入提前 3 分钟窗口但登录未就绪：触发登录检查并等待。
            self.assertIsNone(app._run_scheduled_scenarios(now=epoch - 120))
            app.start.assert_not_called()
            app.check_login.assert_called_once()
            self.assertIn("等待登录", app.state_var.get())
            # 登录/联系人就绪后：自动载入方案并启动开售抢票，只触发一次。
            app.account_status = {"账号A": "有效"}
            app.account_contacts = {"账号A": ["张三"]}
            triggered = app._run_scheduled_scenarios(now=epoch - 100)
            self.assertEqual(triggered, "返校")
            app.start.assert_called_once()
            self.assertEqual(app.start.call_args.args[0], "sale")
            self.assertEqual(record["last_triggered_sale_at"], sale_key)
            self.assertEqual(app.from_var.get(), "长沙")
            self.assertEqual(app.to_var.get(), "邵阳")
            self.assertEqual(app.sale_cfg["sale_time"], "10:00")
            # 模拟下一轮已结束：同一个 sale_key 不会重复启动。
            app._running = False
            app._competition = None
            self.assertIsNone(app._run_scheduled_scenarios(now=epoch - 90))
            self.assertEqual(app.start.call_count, 1)
            self.assertEqual(load_scenarios()["返校"]["last_triggered_sale_at"], sale_key)
            app._run_scheduled_scenarios  # keep ref
        finally:
            _cleanup(app)

    def test_scheduler_observe_mode_and_missed_deadline(self):
        from profile_config import IS_PUBLIC
        if IS_PUBLIC:
            # 公开版不提供只读观测：保存入口拒绝；旧方案记录也不能被静默改成真实下单。
            with self.assertRaises(ValueError):
                make_scenario("返校", {}, sale_time="10:00", auto_mode="observe")
            app, record = self._scheduled_app("sale")
            try:
                record["auto_mode"] = "observe"
                epoch = scenario_sale_datetime(record).timestamp()
                app.account_status = {"账号A": "有效"}
                app.account_contacts = {"账号A": ["张三"]}
                self.assertIsNone(app._run_scheduled_scenarios(now=epoch - 30))
                app.start.assert_not_called()
                logged = [call.args[0] for call in app.log.call_args_list]
                self.assertTrue(any("公开版不支持" in line for line in logged))
            finally:
                _cleanup(app)
        else:
            app, record = self._scheduled_app("observe")
            try:
                epoch = scenario_sale_datetime(record).timestamp()
                app.account_status = {"账号A": "有效"}
                app.account_contacts = {"账号A": ["张三"]}
                self.assertEqual(app._run_scheduled_scenarios(now=epoch - 30), "返校")
                self.assertEqual(app.start.call_args.args[0], "observe")
            finally:
                _cleanup(app)
        app2, record2 = self._scheduled_app("sale")
        try:
            epoch2 = scenario_sale_datetime(record2).timestamp()
            self.assertIsNone(app2._run_scheduled_scenarios(now=epoch2 + 300))
            app2.start.assert_not_called()
            self.assertEqual(record2["last_triggered_sale_at"], scenario_sale_key(record2))
            logged = [call.args[0] for call in app2.log.call_args_list]
            self.assertTrue(any("已错过" in line for line in logged))
        finally:
            _cleanup(app2)

    def test_tray_hide_show_and_exit(self):
        import app as app_module

        class FakeTray:
            def __init__(self):
                self.notes = []
                self.stopped = False

            def notify(self, title, message):
                self.notes.append((title, message))
                return True

            def stop(self):
                self.stopped = True

        app = app_module.App()
        try:
            fake_tray = FakeTray()
            app._tray = fake_tray
            app._shutdown = MagicMock()
            with patch.object(app_module, "ask_close_action", return_value="tray") as ask:
                app._on_close()  # 普通关闭 → 先弹询问，选择保留到托盘
            ask.assert_called_once()
            self.assertTrue(ask.call_args.kwargs.get("tray_available"))
            self.assertEqual(app.state(), "withdrawn")
            app._shutdown.assert_not_called()
            self.assertTrue(app._tray_hint_shown)
            self.assertEqual(len(fake_tray.notes), 1)
            app._on_tray_action("show")
            self.assertEqual(app.state(), "normal")
            app._on_tray_action("exit")  # 托盘退出 → 真正 shutdown
            app._shutdown.assert_called_once()
        finally:
            _cleanup(app)

    def test_close_cancel_keeps_window_open_and_exit_shuts_down(self):
        import app as app_module

        class FakeTray:
            def notify(self, *args, **kwargs):
                return True

            def stop(self):
                pass

        app = app_module.App()
        try:
            app._tray = FakeTray()
            app._shutdown = MagicMock()
            with patch.object(app_module, "ask_close_action", return_value="cancel"):
                app._on_close()
            self.assertEqual(app.state(), "normal")
            app._shutdown.assert_not_called()
            with patch.object(app_module, "ask_close_action", return_value="exit"):
                app._on_close()
            app._shutdown.assert_called_once()
        finally:
            _cleanup(app)

    def test_close_confirm_dialog_offers_three_choices(self):
        from close_confirm import CloseConfirmDialog
        root = tk.Tk()
        root.withdraw()
        try:
            dialog = CloseConfirmDialog(root, tray_available=True)
            try:
                dialog.update_idletasks()
                self.assertEqual(list(dialog.action_buttons.keys()), ["tray", "exit", "cancel"])
                self.assertEqual(dialog.action_buttons["tray"].cget("text"), "保留到托盘")
                self.assertEqual(dialog.action_buttons["exit"].cget("text"), "退出程序")
                self.assertEqual(dialog.action_buttons["cancel"].cget("text"), "取消")
                dialog.action_buttons["tray"].invoke()
                self.assertEqual(dialog.result, "tray")
            finally:
                try:
                    dialog.destroy()
                except Exception:
                    pass
            dialog2 = CloseConfirmDialog(root, tray_available=False)
            try:
                self.assertEqual(set(dialog2.action_buttons.keys()), {"exit", "cancel"})
                dialog2.action_buttons["cancel"].invoke()
                self.assertEqual(dialog2.result, "cancel")
            finally:
                try:
                    dialog2.destroy()
                except Exception:
                    pass
        finally:
            root.destroy()

    def test_tray_unavailable_falls_back_to_normal_close(self):
        import app as app_module

        class NoTray:
            def __init__(self, *args, **kwargs):
                pass

            def start(self):
                return False

        app = app_module.App()
        try:
            app._tray = None
            app._shutdown = MagicMock()
            with patch.object(app_module, "SystemTray", NoTray), \
                    patch.object(app_module, "ask_close_action", return_value="exit") as ask:
                app._on_close()
            ask.assert_called_once()
            self.assertFalse(ask.call_args.kwargs.get("tray_available"))
            app._shutdown.assert_called_once()
            self.assertEqual(app.state(), "normal")
            logged = [line for line in app._log_buffer]  # noqa: F841 仅确认字段存在
        finally:
            _cleanup(app)

    def test_scenario_dialog_save_load_delete(self):
        import app as app_module
        from scenario_dialog import ScenarioDialog
        app = app_module.App()
        try:
            app.from_var.set("张家界")
            app.to_var.set("长沙")
            app.date_var.set("2027-01-07")
            app.trains_var.set("T3647")
            app.selected_seats = ["一等座"]
            app.contact_vars = {"张三": tk.BooleanVar(value=True)}
            app.contact_ticket_vars = {"张三": tk.StringVar(value="成人票")}
            dialog = ScenarioDialog(app)
            try:
                from profile_config import IS_PUBLIC
                if IS_PUBLIC:
                    self.assertFalse(hasattr(dialog, "observe_check"), "公开版场景方案不应出现只读观测入口")
                else:
                    self.assertTrue(hasattr(dialog, "observe_check"))
                from ui_dialogs import TimePicker
                self.assertIsInstance(dialog.sale_time_picker, TimePicker)
                self.assertEqual(str(dialog.sale_time_picker.hour_box.cget("state")), "readonly")
                self.assertEqual(str(dialog.sale_time_picker.minute_box.cget("state")), "readonly")
                # 模拟点击下拉选择 15:45：选择器应写回 HH:MM 变量并联动提示。
                dialog.sale_time_picker.hour_var.set("15")
                dialog.sale_time_picker.minute_var.set("45")
                dialog.sale_time_picker._changed()
                self.assertEqual(dialog.sale_time_var.get(), "15:45")
                dialog.name_var.set("假期")
                dialog.sale_date_var.set("2027-01-06")
                dialog.lead_var.set("5")
                dialog.auto_var.set(True)
                dialog._save()
                self.assertIn("假期", app.scenarios)
                self.assertEqual(app.scenarios["假期"]["lead_minutes"], 5)
                self.assertEqual(app.scenarios["假期"]["sale_time"], "15:45")
                self.assertTrue(app.scenarios["假期"]["auto_start"])
                app.from_var.set("北京南")
                app.trains_var.set("")
                dialog.refresh(select="假期")
                dialog._load_selected()
                self.assertEqual(app.from_var.get(), "张家界")
                self.assertEqual(app.trains_var.get(), "T3647")
                with patch.object(app_module.messagebox, "askyesno", return_value=True):
                    dialog._delete_selected()
                self.assertNotIn("假期", app.scenarios)
            finally:
                try:
                    dialog._close()
                except Exception:
                    pass
            self.assertIsNone(app._scenario_dialog)
        finally:
            _cleanup(app)


if __name__ == "__main__":
    unittest.main()
