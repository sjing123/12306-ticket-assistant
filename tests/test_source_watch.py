# -*- coding: utf-8 -*-
"""源码更新检测：快照对比与「源码已更新，请重启」只提醒一次。"""
from __future__ import annotations

import os
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import source_watch


class SourceWatchTest(unittest.TestCase):
    def test_snapshot_and_changed_detection(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "ticket_core"))
            app_py = os.path.join(tmp, "app.py")
            core_py = os.path.join(tmp, "ticket_core", "engine.py")
            with open(app_py, "w", encoding="utf-8") as fh:
                fh.write("a=1\n")
            with open(core_py, "w", encoding="utf-8") as fh:
                fh.write("b=2\n")
            before = source_watch.snapshot_source_files(tmp)
            self.assertIn("app.py", before)
            self.assertIn("ticket_core/engine.py", before)
            self.assertEqual(source_watch.changed_source_files(before, before), [])
            with open(app_py, "a", encoding="utf-8") as fh:
                fh.write("a=22\n")
            after = source_watch.snapshot_source_files(tmp)
            self.assertEqual(source_watch.changed_source_files(before, after), ["app.py"])
            os.remove(core_py)
            after2 = source_watch.snapshot_source_files(tmp)
            self.assertIn("ticket_core/engine.py", source_watch.changed_source_files(before, after2))
            self.assertIsNone(source_watch.snapshot_source_files(os.path.join(tmp, "missing")))

    def test_app_check_source_updates_notifies_once(self):
        import app as app_module

        with tempfile.TemporaryDirectory() as tmp:
            module_py = os.path.join(tmp, "mod.py")
            with open(module_py, "w", encoding="utf-8") as fh:
                fh.write("x=1\n")
            baseline = source_watch.snapshot_source_files(tmp)

            class FakeVar:
                def __init__(self):
                    self.value = ""

                def set(self, value):
                    self.value = value

            logged = []
            fake = SimpleNamespace(
                _source_change_notified=False, _source_snapshot=baseline,
                _last_source_check=0.0, log=lambda message: logged.append(message),
                state_var=FakeVar(), _tray=None,
            )
            with patch.object(app_module, "HERE", tmp):
                # 未变化时不提示
                self.assertFalse(app_module.App._check_source_updates(fake, now=100.0))
                time.sleep(0.01)
                with open(module_py, "a", encoding="utf-8") as fh:
                    fh.write("x=22\n")
                self.assertTrue(app_module.App._check_source_updates(fake, now=200.0))
            self.assertTrue(fake._source_change_notified)
            self.assertIn("源码已更新", logged[-1])
            self.assertIn("源码已更新", fake.state_var.value)
            # 提醒一次后不再重复（即使再次变化）
            self.assertFalse(app_module.App._check_source_updates(fake, now=999.0))
            self.assertEqual(len(logged), 1)


if __name__ == "__main__":
    unittest.main()
