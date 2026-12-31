# -*- coding: utf-8 -*-
"""UI 布局回归：ScrollFrame 滚动兜底、开售弹窗按内容自适应不裁剪。"""
from __future__ import annotations

import tkinter as tk
import unittest
from pathlib import Path


def _tk_available() -> bool:
    try:
        root = tk.Tk()
        root.destroy()
        return True
    except Exception:
        return False


@unittest.skipUnless(_tk_available(), "Tk display not available")
class UiLayoutTest(unittest.TestCase):
    def test_scrollframe_keeps_full_content_and_shows_scrollbars_when_small(self):
        from ui_kit import ScrollFrame

        root = tk.Tk()
        root.geometry("360x260+0+0")
        try:
            scroll = ScrollFrame(root, bg="#ffffff")
            scroll.pack(fill="both", expand=True)
            content = tk.Frame(scroll.inner, bg="#ffffff", width=620, height=520)
            content.pack_propagate(False)
            content.pack()
            root.update_idletasks()
            root.update()
            scroll._update_scroll()
            root.update_idletasks()
            self.assertTrue(scroll.vscroll.winfo_ismapped())
            self.assertTrue(scroll.xscroll.winfo_ismapped())
            region = str(scroll.canvas.cget("scrollregion"))
            numbers = [float(v) for v in region.split()]
            self.assertGreaterEqual(numbers[2], 620)
            self.assertGreaterEqual(numbers[3], 520)
        finally:
            root.destroy()

    def test_sale_plan_preview_shows_mode_estimate_rotation_and_clock(self):
        import app as app_module
        from domain import TripTarget
        from server_clock import clear_last_clock_sync, record_last_clock_sync

        root = tk.Tk()
        root.geometry("1000x720+0+0")
        root.update()
        root.sale_cfg = {
            "sale_date": "2099-12-17", "sale_time": "12:15", "presale_days": 15,
            "sale_lead_seconds": 20, "sale_window_seconds": 30,
            "turbo_sale": False, "sale_interval": 3.0,
        }
        root._last_turbo_interval = None
        root._last_experiment_tag = ""
        root._save_preferences = lambda: None
        target = TripTarget(
            "北京南", "上海虹桥", "VNP", "AOH", "2099-12-18",
            trains=("T3591", "T6291"), seats=("二等座",), passengers=("张三",), sale_time="12:15",
        )
        clear_last_clock_sync()
        dialog = None
        try:
            dialog = app_module.SaleModeDialog(root, target)
            dialog.update_idletasks()
            text = dialog.plan_var.get()
            self.assertIn("标准模式（极速开售默认关闭）", text)
            self.assertIn("冲刺窗口内预计约 10 次查票", text)
            self.assertIn("最近校时：暂无记录", text)
            self.assertIn("候选车次轮换", text)
            self.assertIn("暂避 2.5 秒", text)
            self.assertNotIn("开售边界探测", text)

            record_last_clock_sync(offset=-0.123, uncertainty=0.020, kind="precise")
            dialog._update_plan()
            text = dialog.plan_var.get()
            self.assertIn("最近校时（极速精校时，以实测为准）", text)
            self.assertIn("本机偏差 -123 ms", text)
            self.assertIn("估算误差 ±20 ms", text)

            dialog.turbo_var.set(True)
            dialog._on_turbo_toggle()
            dialog.update_idletasks()
            text = dialog.plan_var.get()
            self.assertIn("极速开售已手动开启", text)
            self.assertIn("100 次常规查票", text)
            self.assertIn("41 次开售边界探测", text)
            self.assertIn("4 连接 × 25 ms 错峰", text)
        finally:
            clear_last_clock_sync()
            if dialog is not None:
                try:
                    dialog.destroy()
                except Exception:
                    pass
            root.destroy()


class AppStartupOrderTest(unittest.TestCase):
    def test_dialog_exports_are_imported_before_main_guard(self):
        """防止再次出现 `python app.py` 时 main() 先执行导致 TimePicker 等 NameError。"""
        source = Path(__file__).resolve().parents[1].joinpath("app.py").read_text(encoding="utf-8")
        export_at = source.index("from ui_dialogs import")
        main_at = source.index("\ndef main():")
        guard_at = source.index('if __name__ == "__main__":')
        self.assertLess(export_at, main_at)
        self.assertLess(main_at, guard_at)
        import app as app_module
        self.assertTrue(hasattr(app_module, "TimePicker"))
        self.assertTrue(hasattr(app_module, "SaleModeDialog"))

    def test_sale_dialog_auto_fits_content_and_actions_visible(self):
        import app as app_module
        from domain import TripTarget

        root = tk.Tk()
        root.geometry("1000x720+0+0")
        root.update()
        root.sale_cfg = {
            "sale_date": "2099-12-17", "sale_time": "12:15", "presale_days": 15,
            "sale_lead_seconds": 20, "sale_window_seconds": 60,
            "turbo_sale": True, "sale_interval": 0.15,
        }
        root._last_turbo_interval = None
        root._last_experiment_tag = ""
        root._save_preferences = lambda: None
        target = TripTarget(
            "北京南", "上海虹桥", "VNP", "AOH", "2099-12-18",
            seats=("二等座",), passengers=("张三",), sale_time="12:15",
        )
        dialog = None
        try:
            dialog = app_module.SaleModeDialog(root, target)
            dialog.update_idletasks()
            dialog.update()
            from profile_config import IS_PUBLIC
            if IS_PUBLIC:
                self.assertFalse(hasattr(dialog, "observe_check"), "公开版开售弹窗不应出现只读观测入口")
                self.assertNotIn("只读观测", str(dialog.mode_banner.cget("text")))
                self.assertNotIn("只读观测", dialog.plan_var.get())
                self.assertEqual(dialog.title(), "开售模式 · 预约开抢【真实下单】")
            else:
                self.assertTrue(hasattr(dialog, "observe_check"))
            actions = dialog._actions_frame
            actions_bottom = actions.winfo_y() + actions.winfo_height()
            viewport_h = dialog.sale_scroll.canvas.winfo_height()
            # 弹窗按屏幕可用高度自适应：不能要求所有环境都达到 760px（GitHub Windows 虚拟机
            # 屏幕高度 768，扣除边距后可用 688px）；屏幕够高时完整显示，不够高时必须出现
            # 垂直滚动条且能滚动到底部按钮，保证「开始开售抢票」不被裁剪。
            avail_h = max(520, dialog.winfo_screenheight() - 80)
            self.assertLessEqual(dialog.winfo_height(), avail_h)
            self.assertGreaterEqual(dialog.winfo_height(), min(760, avail_h))
            if actions_bottom > viewport_h + 2:
                self.assertTrue(dialog.sale_scroll.vscroll.winfo_ismapped())
                dialog.sale_scroll.canvas.yview_moveto(1.0)
                dialog.update_idletasks()
                dialog.update()
                content_bottom = dialog.sale_scroll.canvas.canvasy(0) + viewport_h
                self.assertGreaterEqual(content_bottom + 2, dialog.sale_scroll.inner.winfo_reqheight())
            else:
                self.assertFalse(dialog.sale_scroll.vscroll.winfo_ismapped())
        finally:
            if dialog is not None:
                try:
                    dialog.destroy()
                except Exception:
                    pass
            root.destroy()

    def test_sale_dialog_adapts_to_768_screen_and_actions_stay_reachable(self):
        """复现 GitHub Windows runner（屏幕高 768 → 可用 688）：不再要求固定 760。"""
        import app as app_module
        from domain import TripTarget

        root = tk.Tk()
        root.geometry("1000x720+0+0")
        root.update()
        root.sale_cfg = {
            "sale_date": "2099-12-17", "sale_time": "12:15", "presale_days": 15,
            "sale_lead_seconds": 20, "sale_window_seconds": 60,
            "turbo_sale": True, "sale_interval": 0.15,
        }
        root._last_turbo_interval = None
        root._last_experiment_tag = ""
        root._save_preferences = lambda: None
        target = TripTarget(
            "北京南", "上海虹桥", "VNP", "AOH", "2099-12-18",
            seats=("二等座",), passengers=("张三",), sale_time="12:15",
        )
        dialog = None
        try:
            dialog = app_module.SaleModeDialog(root, target)
            # 模拟 768 高的远程桌面：原拟合逻辑会把窗口限制到 688 并启用纵向滚动。
            dialog.winfo_screenheight = lambda: 768
            dialog._fit_sale_dialog()
            dialog.update_idletasks()
            dialog.update()
            self.assertLessEqual(dialog.winfo_height(), 688)
            self.assertGreaterEqual(dialog.winfo_height(), 640)
            actions = dialog._actions_frame
            actions_bottom = actions.winfo_y() + actions.winfo_height()
            canvas = dialog.sale_scroll.canvas
            viewport_h = canvas.winfo_height()
            # 小屏上操作按钮在折叠线下方：必须通过纵向滚动可达，而不是裁剪窗口。
            self.assertGreater(actions_bottom, viewport_h)
            self.assertTrue(dialog.sale_scroll.vscroll.winfo_ismapped())
            canvas.yview_moveto(1.0)
            dialog.update_idletasks()
            dialog.update()
            self.assertGreaterEqual(
                canvas.canvasy(0) + viewport_h + 2,
                dialog.sale_scroll.inner.winfo_reqheight(),
            )
            # 滚动到底后，「开始开售抢票」按钮的可视区域应落入滚动画布窗口内。
            self.assertTrue(dialog.start_btn.winfo_ismapped())
        finally:
            if dialog is not None:
                try:
                    dialog.destroy()
                except Exception:
                    pass
            root.destroy()


if __name__ == "__main__":
    unittest.main()
