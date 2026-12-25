# -*- coding: utf-8 -*-
"""系统托盘封装：优先使用 pystray + Pillow；缺失或失败时返回不可用，由界面回退为普通关闭。"""
from __future__ import annotations

import threading

TRAY_TITLE = "12306 选票助手"


class SystemTray:
    def __init__(
        self, on_show, on_exit, title: str = TRAY_TITLE, name: str = "ticket12306",
        on_restart=None, on_check_update=None,
    ):
        self._on_show = on_show
        self._on_exit = on_exit
        self._on_restart = on_restart
        self._on_check_update = on_check_update
        self.title = str(title)
        self.name = str(name)
        self._icon = None
        self._thread = None
        self._started = False

    @property
    def active(self) -> bool:
        return bool(self._started and self._icon is not None)

    @staticmethod
    def _make_image():
        from PIL import Image, ImageDraw

        image = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        draw = ImageDraw.Draw(image)
        # 蓝色圆角底 + 白色车票图形（不依赖中文字体）。
        draw.rounded_rectangle((2, 2, 61, 61), radius=14, fill=(37, 99, 235, 255))
        draw.rounded_rectangle((13, 21, 50, 43), radius=5, fill=(255, 255, 255, 255))
        draw.line((14, 32, 49, 32), fill=(37, 99, 235, 255), width=2)
        for x in range(19, 48, 5):
            draw.ellipse((x - 1, 15, x + 1, 19), fill=(255, 255, 255, 255))
            draw.ellipse((x - 1, 45, x + 1, 49), fill=(255, 255, 255, 255))
        return image

    def start(self) -> bool:
        if self._started:
            return True
        try:
            import pystray
        except Exception:
            return False
        try:
            image = self._make_image()
            items = [pystray.MenuItem("显示主窗口", self._handle_show, default=True)]
            if callable(self._on_check_update):
                items.append(pystray.MenuItem("检查新版本", self._handle_check_update))
            if callable(self._on_restart):
                items.append(pystray.MenuItem("退出并重启更新", self._handle_restart))
            items.append(pystray.MenuItem("退出程序", self._handle_exit))
            menu = pystray.Menu(*items)
            icon = pystray.Icon(self.name, image, self.title, menu)
            self._icon = icon
            if hasattr(icon, "run_detached"):
                icon.run_detached()
            else:  # pragma: no cover - 非 Windows 兜底
                self._thread = threading.Thread(
                    target=icon.run, name="ticket-tray", daemon=True,
                )
                self._thread.start()
            self._started = True
            return True
        except Exception:
            self._icon = None
            self._started = False
            return False

    def _handle_show(self, *_args) -> None:
        try:
            self._on_show()
        except Exception:
            pass

    def _handle_exit(self, *_args) -> None:
        try:
            self._on_exit()
        except Exception:
            pass

    def _handle_restart(self, *_args) -> None:
        try:
            self._on_restart()
        except Exception:
            pass

    def _handle_check_update(self, *_args) -> None:
        try:
            self._on_check_update()
        except Exception:
            pass

    def notify(self, title: str, message: str) -> bool:
        icon = self._icon
        if icon is None:
            return False
        try:
            notify = getattr(icon, "notify", None)
            if callable(notify):
                notify(message, title)
                return True
        except Exception:
            pass
        return False

    def stop(self) -> None:
        icon = self._icon
        self._icon = None
        self._started = False
        if icon is not None:
            try:
                icon.stop()
            except Exception:
                pass
