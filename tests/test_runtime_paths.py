# -*- coding: utf-8 -*-
import os
import sys
import unittest
from unittest.mock import patch

import runtime_paths


class RuntimePathTest(unittest.TestCase):
    def test_source_mode_uses_module_directory(self):
        with patch.object(sys, "frozen", False, create=True):
            self.assertEqual(
                runtime_paths.app_dir(),
                os.path.dirname(os.path.abspath(runtime_paths.__file__)),
            )

    def test_frozen_mode_uses_executable_directory_not_temp(self):
        with patch.object(sys, "frozen", True, create=True), \
                patch.object(sys, "executable", r"C:\Apps\Ticket\12306抢票工具.exe"), \
                patch.object(sys, "_MEIPASS", r"C:\Users\Other\Temp\_MEI123", create=True):
            self.assertEqual(runtime_paths.app_dir(), r"C:\Apps\Ticket")
            self.assertEqual(runtime_paths.resource_dir(), r"C:\Users\Other\Temp\_MEI123")


if __name__ == "__main__":
    unittest.main()
