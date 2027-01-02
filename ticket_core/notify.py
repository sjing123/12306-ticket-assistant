# -*- coding: utf-8 -*-
"""通知通道：同步发送函数 + 不阻塞交易线程的异步队列。"""
from __future__ import annotations

import json
import logging
import os
import queue
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import uuid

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


def feishu(webhook: str, title: str, text: str) -> None:
    """飞书自定义机器人（webhook）：POST {"msg_type":"text","content":{"text":...}}。"""
    if not webhook:
        return
    body_text = "%s\n%s" % (title, text)
    raw = _post_json(webhook, {"msg_type": "text", "content": {"text": body_text}})
    body = _read_json_response(raw)
    if isinstance(body, dict):
        code = body.get("code", body.get("StatusCode"))
        if code not in (None, 0, "0"):
            raise RuntimeError("飞书返回业务失败（code=%s）" % redact_text(code))


def dingtalk(webhook: str, title: str, text: str) -> None:
    """钉钉自定义机器人（webhook）：POST {"msgtype":"text","text":{"content":...}}。"""
    if not webhook:
        return
    body_text = "%s\n%s" % (title, text)
    raw = _post_json(webhook, {"msgtype": "text", "text": {"content": body_text}})
    body = _read_json_response(raw)
    if isinstance(body, dict):
        code = body.get("errcode")
        if code not in (None, 0, "0"):
            raise RuntimeError("钉钉返回业务失败（errcode=%s）" % redact_text(code))


def custom_webhook(url: str, title: str, text: str) -> None:
    """自定义 Webhook：POST JSON {"title": title, "text": text}，HTTP 非 2xx 视为失败。"""
    if not url:
        return
    _post_json(url, {"title": title, "text": text})


def send_all_sync(cfg: NotifyConfig, title: str, text: str) -> list[str]:
    """依次发送已配置渠道；返回失败渠道名，不记录密钥或完整 URL。"""
    body = "%s\n%s" % (title, text)
    failures: list[str] = []
    channels = (
        ("企业微信", lambda: wecom(cfg.wecom_webhook, body)),
        ("Server酱", lambda: serverchan(cfg.serverchan_key, title, text)),
        ("Bark", lambda: bark(cfg.bark_url, title, text)),
        ("飞书", lambda: feishu(getattr(cfg, "feishu_webhook", ""), title, text)),
        ("钉钉", lambda: dingtalk(getattr(cfg, "dingtalk_webhook", ""), title, text)),
        ("自定义Webhook", lambda: custom_webhook(getattr(cfg, "custom_webhook", ""), title, text)),
    )
    for name, action in channels:
        if name == "企业微信" and not cfg.wecom_webhook:
            continue
        if name == "Server酱" and not cfg.serverchan_key:
            continue
        if name == "Bark" and not cfg.bark_url:
            continue
        if name == "飞书" and not getattr(cfg, "feishu_webhook", ""):
            continue
        if name == "钉钉" and not getattr(cfg, "dingtalk_webhook", ""):
            continue
        if name == "自定义Webhook" and not getattr(cfg, "custom_webhook", ""):
            continue
        try:
            action()
        except Exception as exc:
            failures.append(name)
            logger.warning("通知渠道 %s 发送失败：%s", name, redact_text(exc.__class__.__name__))
    return failures


class AsyncNotifier:
    """有界异步队列。下单线程只入队；相同待发消息自动合并。"""

    def __init__(
        self, config: NotifyConfig | None = None, *, sender=None, maxsize: int = 100,
        timer_store: str | None = None,
    ):
        self.config = config or NotifyConfig()
        self._sender = sender or (lambda title, text: send_all_sync(self.config, title, text))
        self._queue: queue.Queue = queue.Queue(maxsize=maxsize)
        self._pending: set[tuple[str, str]] = set()
        self._timers: set[threading.Timer] = set()
        self._scheduled_records: dict[str, dict] = {}
        self._timer_store = timer_store
        self._lock = threading.Lock()
        self._closed = False
        self._thread = None
        if self.config.enabled or sender is not None:
            self._thread = threading.Thread(
                target=self._worker, name="ticket-notify", daemon=True
            )
            self._thread.start()
        if self._thread is not None:
            self._load_pending_timers()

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

    def _save_timers_locked(self) -> None:
        """原子写入待触发延迟提醒；调用方需持有 _lock。"""
        if not self._timer_store:
            return
        try:
            directory = os.path.dirname(os.path.abspath(self._timer_store))
            os.makedirs(directory, exist_ok=True)
            payload = {"schema": 1, "timers": list(self._scheduled_records.values())}
            fd, tmp_path = tempfile.mkstemp(prefix="notify_timers_", suffix=".tmp", dir=directory)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(payload, fh, ensure_ascii=False, indent=2)
                os.replace(tmp_path, self._timer_store)
            finally:
                if os.path.exists(tmp_path):
                    try:
                        os.remove(tmp_path)
                    except OSError:
                        pass
        except Exception as exc:
            logger.warning("通知定时器持久化失败：%s", redact_text(exc.__class__.__name__))

    def _load_pending_timers(self) -> None:
        """启动时恢复尚未到期的延迟提醒（如付款提醒），已过期的直接丢弃。"""
        if not self._timer_store or not os.path.exists(self._timer_store):
            return
        try:
            with open(self._timer_store, "r", encoding="utf-8") as fh:
                payload = json.load(fh)
            records = payload.get("timers", []) if isinstance(payload, dict) else payload
            if not isinstance(records, list):
                records = []
        except Exception as exc:
            logger.warning("读取通知定时器失败：%s", redact_text(exc.__class__.__name__))
            records = []
        now = time.time()
        for record in records:
            if not isinstance(record, dict):
                continue
            try:
                due = float(record.get("due", 0) or 0)
                title = str(record.get("title") or "")
                text = str(record.get("text") or "")
                timer_id = str(record.get("id") or uuid.uuid4().hex)
            except (TypeError, ValueError):
                continue
            if not title or not text or due <= now:
                continue
            self._arm_timer(due - now, title, text, timer_id=timer_id, due=due)
        with self._lock:
            self._save_timers_locked()

    def _arm_timer(
        self, delay: float, title: str, text: str, *, timer_id: str | None = None,
        due: float | None = None,
    ) -> bool:
        if self._thread is None:
            return False
        timer = None
        timer_id = timer_id or uuid.uuid4().hex
        record = {
            "id": timer_id,
            "due": float(due if due is not None else time.time() + max(0.0, delay)),
            "title": str(title),
            "text": str(text),
        }

        def fire():
            with self._lock:
                self._timers.discard(timer)
                self._scheduled_records.pop(timer_id, None)
                self._save_timers_locked()
            self.send(record["title"], record["text"])

        delay = max(0.0, float(delay))
        timer = threading.Timer(delay, fire)
        timer.daemon = True
        with self._lock:
            if self._closed:
                return False
            self._timers.add(timer)
            self._scheduled_records[timer_id] = record
            self._save_timers_locked()
        timer.start()
        return True

    def send_after(self, delay_seconds: float, title: str, text: str) -> bool:
        """延迟发送提醒；配置 timer_store 时，未到期提醒在应用重启后恢复。"""
        return self._arm_timer(delay_seconds, title, text)

    def reconfigure(self, config: NotifyConfig) -> None:
        """更新通知渠道；若从禁用变为启用且尚无工作线程，则启动并恢复未到期提醒。"""
        start_worker = False
        with self._lock:
            self.config = config
            if self._thread is None and not self._closed and config.enabled:
                self._thread = threading.Thread(
                    target=self._worker, name="ticket-notify", daemon=True
                )
                self._thread.start()
                start_worker = True
        if start_worker:
            self._load_pending_timers()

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
