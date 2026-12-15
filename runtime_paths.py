# -*- coding: utf-8 -*-
"""运行时目录：源码运行用项目目录，打包成 EXE 后用 EXE 所在目录保存用户数据。"""
from __future__ import annotations

import os
import sys


def app_dir() -> str:
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def resource_dir() -> str:
    """只读资源目录；PyInstaller 单文件模式的资源解压目录。"""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return os.path.abspath(sys._MEIPASS)
    return app_dir()
