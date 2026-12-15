# -*- coding: utf-8 -*-
"""无控制台启动器：自动选择已安装 requests、PyYAML、tkinter 的 pythonw。"""
import os
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(sys.argv[0]))
APP = os.path.join(HERE, "app.py")
ERROR_LOG = os.path.join(HERE, "cache", "app_error.log")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _same_path(a, b):
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def _can_import(exe):
    try:
        result = subprocess.run(
            [exe, "-B", "-c", "import requests, yaml, tkinter"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=8, creationflags=NO_WINDOW,
        )
        return result.returncode == 0
    except Exception:
        return False


def _show_error(message):
    try:
        os.makedirs(os.path.dirname(ERROR_LOG), exist_ok=True)
        with open(ERROR_LOG, "a", encoding="utf-8") as fh:
            fh.write("[%s] 启动器：%s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), message))
    except Exception:
        pass
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(0, message, "12306 抢票工具 - 启动失败", 0x10)
    except Exception:
        pass


def _candidates():
    result = []
    for value in (
        os.environ.get("TICKET12306_PYTHONW", ""),
        os.path.join(HERE, ".venv", "Scripts", "pythonw.exe"),
        r"D:\Python\Python3.10\pythonw.exe",
        shutil.which("pythonw") or "",
    ):
        if value and os.path.isfile(value):
            result.append(value)
    return result


def main():
    if _can_import(sys.executable):
        sys.path.insert(0, HERE)
        import app
        app.main()
        return
    for candidate in _candidates():
        if _same_path(candidate, sys.executable):
            continue
        if _can_import(candidate):
            subprocess.Popen([candidate, "-B", APP], cwd=HERE)
            return
    _show_error(
        "未找到已安装 requests、PyYAML 与 tkinter 的 Python。\n"
        "请安装依赖：python -m pip install -r requirements.txt\n"
        "或设置环境变量 TICKET12306_PYTHONW 指向可用的 pythonw.exe。"
    )


if __name__ == "__main__":
    main()
