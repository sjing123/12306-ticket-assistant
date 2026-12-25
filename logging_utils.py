# -*- coding: utf-8 -*-
"""统一日志、脱敏与日志轮转。"""
from __future__ import annotations

import logging
import os
import re
from logging.handlers import RotatingFileHandler


_PARAM_RE = re.compile(
    r"(?i)((?:key|token|sendkey|authorization|cookie|tk|uamtk|jsessionid|rail_deviceid)\s*[=:]\s*)([^&;\s\r\n]+)"
)
_FTQQ_RE = re.compile(r"(https://sctapi\.ftqq\.com/)([^/\s]+)(\.send)", re.I)
_BARK_RE = re.compile(r"(?i)(https?://api\.day\.app/)([^/\s?#]+)")
_URL_SECRET_RE = re.compile(r"(?i)(https?://[^\s?]+/)([^/\s]{16,})")


def redact_text(text: object) -> str:
    value = str(text or "")
    value = _FTQQ_RE.sub(r"\1***\3", value)
    value = _BARK_RE.sub(r"\1***", value)
    value = _PARAM_RE.sub(r"\1***", value)
    # 常见通知 Webhook/自建 Bark 地址把长密钥放在路径段中。
    value = _URL_SECRET_RE.sub(
        lambda m: m.group(0) if any(h in m.group(1).lower() for h in ("weixin.qq.com/", "api.day.app/"))
        else m.group(1) + "***",
        value,
    )
    return value


class _RedactFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact_text(super().format(record))


class _AccountDefaultFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if not hasattr(record, "account"):
            record.account = ""
        return True


class GuiLogHandler(logging.Handler):
    """把日志推到 Tk 事件队列；回调只做线程安全入队，不直接碰控件。"""

    def __init__(self, callback):
        super().__init__()
        self.callback = callback
        self.setFormatter(_RedactFormatter("[%(asctime)s] %(levelname)s %(account)s%(message)s", "%H:%M:%S"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.callback(self.format(record))
        except Exception:
            return


def configure_logging(log_dir: str, *, console: bool = False, gui_callback=None, level: int = logging.INFO):
    """配置项目 logger；重复调用先清理旧 handler，避免测试/重开窗口重复输出。"""
    os.makedirs(log_dir, exist_ok=True)
    logger = logging.getLogger("ticket12306")
    logger.setLevel(level)
    logger.propagate = False
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass

    account_filter = _AccountDefaultFilter()
    file_formatter = _RedactFormatter("%(asctime)s %(levelname)s %(account)s%(message)s")
    file_handler = RotatingFileHandler(
        os.path.join(log_dir, "ticket12306.log"),
        maxBytes=2 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    file_handler.setFormatter(file_formatter)
    file_handler.addFilter(account_filter)
    logger.addHandler(file_handler)

    if console:
        stream = logging.StreamHandler()
        stream.setFormatter(file_formatter)
        stream.addFilter(account_filter)
        logger.addHandler(stream)

    if gui_callback is not None:
        handler = GuiLogHandler(gui_callback)
        handler.addFilter(account_filter)
        logger.addHandler(handler)
    # 本地结构化遥测（默认开启，仅写 cache/telemetry；可用环境变量关闭）。
    try:
        import os as _os
        import telemetry as _telemetry
        try:
            from profile_config import IS_PUBLIC as _IS_PUBLIC
        except Exception:
            _IS_PUBLIC = False
        flag = str(_os.environ.get(
            "TICKET12306_TELEMETRY", "0" if _IS_PUBLIC else "1",
        )).strip().lower()
        if flag not in ("0", "false", "off", "no"):
            telemetry_dir = _os.path.join(
                _os.path.dirname(_os.path.abspath(log_dir)), "telemetry",
            )
            _telemetry.configure_telemetry(telemetry_dir)
        else:
            _telemetry.configure_telemetry(None)
    except Exception:
        pass
    return logger


def account_prefix(account: str = "") -> str:
    return ("[%s] " % account) if account else ""
