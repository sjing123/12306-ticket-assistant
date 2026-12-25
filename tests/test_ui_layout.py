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
            actions = dialog._actions_frame
            self.assertLessEqual(actions.winfo_y() + actions.winfo_height(), dialog.winfo_height())
            self.assertGreaterEqual(dialog.winfo_height(), 760)
            self.assertFalse(dialog.sale_scroll.vscroll.winfo_ismapped())
        finally:
            if dialog is not None:
                try:
                    dialog.destroy()
                except Exception:
                    pass
            root.destroy()


if __name__ == "__main__":
    unittest.main()
