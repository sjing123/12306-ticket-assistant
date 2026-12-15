# -*- coding: utf-8 -*-
"""通知通道：同步发送函数 + 不阻塞交易线程的异步队列。"""
from __future__ import annotations

import json
import logging
import queue
import threading
import urllib.parse
import urllib.request

from domain import NotifyConfig
from logging_utils import redact_text

logger = logging.getLogger("ticket12306.notify")


def _read_json_response(raw: str):
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


def _post_json(url: str, payload: dict, timeout: float = 6.0) -> str:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "ignore")


def wecom(webhook: str, text: str) -> None:
    if not webhook:
        return
    raw = _post_json(webhook, {"msgtype": "text", "text": {"content": text}})
    body = _read_json_response(raw)
    if not isinstance(body, dict) or int(body.get("errcode", -1)) != 0:
        raise RuntimeError("企业微信返回业务失败")


def serverchan(send_key: str, title: str, text: str) -> None:
    if not send_key:
        return
    url = "https://sctapi.ftqq.com/%s.send" % urllib.parse.quote(send_key, safe="")
    raw = _post_json(url, {"title": title, "desp": text})
    body = _read_json_response(raw)
    if isinstance(body, dict):
        code = body.get("code")
        if code is not None and str(code) not in ("0", "200"):
            raise RuntimeError("Server酱返回业务失败（code=%s）" % redact_text(code))


def bark(base_url: str, title: str, text: str) -> None:
    """使用 POST JSON，避免把标题、正文、密钥放在 URL 与访问日志里。"""
    if not base_url:
        return
    raw = _post_json(base_url, {"title": title, "body": text})
    body = _read_json_response(raw)
    if isinstance(body, dict) and body.get("code") not in (None, 200, "200", 0, "0"):
        raise RuntimeError("Bark 返回业务失败（code=%s）" % redact_text(body.get("code")))


def send_all_sync(cfg: NotifyConfig, title: str, text: str) -> list[str]:
    """依次发送已配置渠道；返回失败渠道名，不记录密钥或完整 URL。"""
    body = "%s\n%s" % (title, text)
    failures: list[str] = []
    channels = (
        ("企业微信", lambda: wecom(cfg.wecom_webhook, body)),
        ("Server酱", lambda: serverchan(cfg.serverchan_key, title, text)),
        ("Bark", lambda: bark(cfg.bark_url, title, text)),
    )
    for name, action in channels:
        if name == "企业微信" and not cfg.wecom_webhook:
            continue
        if name == "Server酱" and not cfg.serverchan_key:
            continue
        if name == "Bark" and not cfg.bark_url:
            continue
        try:
            action()
        except Exception as exc:
            failures.append(name)
            logger.warning("通知渠道 %s 发送失败：%s", name, redact_text(exc.__class__.__name__))
    return failures


class AsyncNotifier:
    """有界异步队列。下单线程只入队；相同待发消息自动合并。"""

    def __init__(self, config: NotifyConfig | None = None, *, sender=None, maxsize: int = 100):
        self.config = config or NotifyConfig()
        self._sender = sender or (lambda title, text: send_all_sync(self.config, title, text))
        self._queue: queue.Queue = queue.Queue(maxsize=maxsize)
        self._pending: set[tuple[str, str]] = set()
        self._timers: set[threading.Timer] = set()
        self._lock = threading.Lock()
        self._closed = False
        self._thread = None
        if self.config.enabled or sender is not None:
            self._thread = threading.Thread(
                target=self._worker, name="ticket-notify", daemon=True
            )
            self._thread.start()

    def _worker(self) -> None:
        while True:
            item = self._queue.get()
            try:
                if item is None:
                    return
                title, text = item
                try:
                    self._sender(title, text)
                except Exception as exc:
                    logger.warning("异步通知发送失败：%s", redact_text(exc.__class__.__name__))
                finally:
                    with self._lock:
                        self._pending.discard(item)
            finally:
                self._queue.task_done()

    def send(self, title: str, text: str) -> bool:
        if self._thread is None:
            return False
        item = (str(title), str(text))
        with self._lock:
            if self._closed:
                return False
            if item in self._pending:
                return True
            try:
                self._queue.put_nowait(item)
            except queue.Full:
                logger.warning("通知队列已满，本次提醒已合并丢弃")
                return False
            self._pending.add(item)
        return True

    def send_after(self, delay_seconds: float, title: str, text: str) -> bool:
        """延迟发送提醒；应用退出时取消尚未触发的提醒。"""
        if self._thread is None:
            return False
        timer = None

        def fire():
            with self._lock:
                self._timers.discard(timer)
            self.send(title, text)

        delay = max(0.0, float(delay_seconds))
        timer = threading.Timer(delay, fire)
        timer.daemon = True
        with self._lock:
            if self._closed:
                return False
            self._timers.add(timer)
        timer.start()
        return True

    def close(self, *, wait: bool = False, timeout: float = 2.0) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            thread = self._thread
            timers = list(self._timers)
            self._timers.clear()
        for timer in timers:
            timer.cancel()
        if thread is None:
            return
        if wait:
            # 等已入队消息发送完，再投停止标记。
            try:
                self._queue.join()
            except Exception:
                pass
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        thread.join(timeout=max(0.1, float(timeout)))

    def pending_count(self) -> int:
        with self._lock:
            return len(self._pending)
