# -*- coding: utf-8 -*-
"""请求层：Cookie、双优先级串行节流、异常分类与响应校验。"""
from __future__ import annotations

from collections import deque
import random
import threading
import time
from email.utils import parsedate_to_datetime

import requests

from errors import (
    AuthExpired, BusinessRejected, EndpointUnavailable, ProtocolChanged,
    RateLimited, TicketError, TransientNetworkError,
)
from logging_utils import redact_text

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

DEFAULT_HEADERS = {
    "User-Agent": UA,
    "Accept": "*/*",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    # 不手动声明 br；交给 requests/urllib3 按已安装的解码器协商。
    "Connection": "keep-alive",
    "Origin": "https://kyfw.12306.cn",
    "Referer": "https://kyfw.12306.cn/otn/leftTicket/init",
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "same-origin",
}

REQUIRED_COOKIES = ("JSESSIONID",)
TOKEN_COOKIES = ("tk", "uamtk")
RECOMMENDED_COOKIES = ("RAIL_DEVICEID", "RAIL_EXPIRATION")

PRIORITY_BACKGROUND = "background"
PRIORITY_TRANSACTION = "transaction"


def missing_from_jar(jar: dict) -> list[str]:
    missing = [key for key in REQUIRED_COOKIES if key not in jar]
    if not any(key in jar for key in TOKEN_COOKIES):
        missing.append("tk/uamtk")
    return missing


def _retry_after_seconds(value: str | None) -> float | None:
    if not value:
        return None
    value = value.strip()
    try:
        return max(0.0, float(value))
    except ValueError:
        try:
            dt = parsedate_to_datetime(value)
            return max(0.0, dt.timestamp() - time.time())
        except (TypeError, ValueError, OverflowError):
            return None


def _message_text(body: dict) -> str:
    raw = body.get("messages") or body.get("msg") or body.get("message") or ""
    if isinstance(raw, (list, tuple)):
        return "；".join(str(item) for item in raw if item not in (None, ""))
    if isinstance(raw, dict):
        return str(raw.get("message") or raw)
    return str(raw)


def looks_like_login(resp, text: str) -> bool:
    url = (getattr(resp, "url", "") or "").lower()
    if any(marker in url for marker in ("/login", "passport", "login.html", "initlogin")):
        return True
    lower = text[:100000].lower()
    return any(marker in lower for marker in ("type=\"password\"", "登录页", "用户登录", "请登录", "扫码登录"))


def check_http_status(resp, step: str) -> None:
    status = int(getattr(resp, "status_code", 0) or 0)
    if status == 401:
        raise AuthExpired("%s：登录态已失效（HTTP 401）" % step)
    if status in (403, 429):
        retry_after = _retry_after_seconds(
            (getattr(resp, "headers", {}) or {}).get("Retry-After")
        )
        raise RateLimited("%s：请求被限流（HTTP %s）" % (step, status), retry_after=retry_after)
    if status == 404:
        raise EndpointUnavailable("%s：接口地址不存在（HTTP 404）" % step)
    if status >= 500:
        raise TransientNetworkError("%s：服务端暂时异常（HTTP %s）" % (step, status))
    if status >= 400:
        raise BusinessRejected("%s：请求失败（HTTP %s）" % (step, status), step=step)


def read_json(resp, step: str, *, require_status: bool = True) -> dict:
    """检查 HTTP/内容类型/业务状态，返回已解析 JSON 对象。"""
    check_http_status(resp, step)
    headers = getattr(resp, "headers", {}) or {}
    content_type = str(headers.get("Content-Type", "") or "").lower()
    try:
        text = resp.text or ""
    except Exception as exc:
        raise ProtocolChanged("%s：响应正文解码失败（%s）" % (step, exc.__class__.__name__)) from exc

    stripped = text.lstrip()
    if "text/html" in content_type or stripped.startswith("<"):
        if looks_like_login(resp, text):
            raise AuthExpired("%s：返回登录页，登录态已失效" % step)
        raise ProtocolChanged("%s：收到 HTML 页面而不是业务 JSON" % step)

    try:
        body = resp.json()
    except ValueError as exc:
        raise ProtocolChanged("%s：响应不是有效 JSON" % step) from exc
    if not isinstance(body, dict):
        raise ProtocolChanged("%s：JSON 顶层结构异常（%s）" % (step, type(body).__name__))

    if require_status:
        status_value = body.get("status")
        if status_value is False or str(status_value).lower() == "false":
            message = _message_text(body) or "服务端返回 status=false"
            if any(word in message for word in ("登录", "login", "会话过期", "用户信息为空")):
                raise AuthExpired("%s：%s" % (step, redact_text(message)))
            raise BusinessRejected("%s：%s" % (step, redact_text(message)), step=step)
        if str(status_value).lower() not in ("true", "1"):
            raise ProtocolChanged("%s：响应缺少有效的 status 字段" % step)
    return body


def read_html(resp, step: str) -> str:
    check_http_status(resp, step)
    try:
        return resp.text or ""
    except Exception as exc:
        raise ProtocolChanged("%s：页面解码失败（%s）" % (step, exc.__class__.__name__)) from exc


class RailSession:
    """同一会话内的请求严格串行；轮询与交易链路使用独立节流参数。"""

    def __init__(
        self,
        cookie_str: str = "",
        min_interval: float = 2.5,
        *,
        background_interval: float | None = None,
        transaction_interval: float = 0.5,
    ):
        self.http = requests.Session()
        self.http.headers.update(DEFAULT_HEADERS)
        background = min_interval if background_interval is None else background_interval
        # 仅防 0/负值：标准节奏的 2.4 秒/0.1 秒下限由调用方（engine/settings）控制；
        # 极速开售（仅开售窗口）会传入更小的合法间隔。
        self.background_interval = max(0.02, float(background))
        self.transaction_interval = max(0.01, float(transaction_interval))
        self._last_call = 0.0
        self.last_send_monotonic = 0.0
        self.last_send_wall = 0.0
        self._pace_lock = threading.Lock()
        self._stats_lock = threading.Lock()
        self._request_stats = {
            "total": 0, "status_200": 0, "status_401": 0, "status_403": 0,
            "status_429": 0, "status_5xx": 0, "status_other": 0, "errors": 0,
            "_rtt_ms": deque(maxlen=200),
        }
        if cookie_str:
            self.set_cookies(cookie_str)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()

    def close(self) -> None:
        try:
            self.http.close()
        except Exception:
            pass

    def set_cookies(self, cookie_str: str) -> None:
        """替换现有 Cookie。值内允许出现等号，按第一个等号切分。"""
        self.http.cookies.clear()
        for pair in (cookie_str or "").split(";"):
            pair = pair.strip()
            if not pair or "=" not in pair:
                continue
            key, value = pair.split("=", 1)
            key = key.strip()
            if not key or key.startswith("$"):
                continue
            self.http.cookies.set(key, value.strip(), domain=".12306.cn", path="/")

    def cookie_header(self) -> str:
        return "; ".join("%s=%s" % (key, value) for key, value in self.http.cookies.get_dict().items())

    def missing(self) -> list[str]:
        return missing_from_jar(self.http.cookies.get_dict())

    def throttle(self, priority: str = PRIORITY_BACKGROUND) -> None:
        interval = (
            self.transaction_interval
            if priority == PRIORITY_TRANSACTION
            else self.background_interval
        )
        with self._pace_lock:
            gap = interval * random.uniform(0.85, 1.15)
            wait = self._last_call + gap - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last_call = time.monotonic()
            self.last_send_monotonic = self._last_call

    def _request(self, method: str, url: str, *, priority: str, **kwargs):
        self.throttle(priority)
        # 节流等待结束后、真正发包前的墙钟时刻，供开售校时剔除等待偏差。
        self.last_send_wall = time.time()
        started_mono = time.monotonic()
        kwargs.setdefault("timeout", 12)
        with self._stats_lock:
            self._request_stats["total"] += 1
        try:
            resp = self.http.request(method, url, **kwargs)
        except requests.RequestException as exc:
            with self._stats_lock:
                self._request_stats["errors"] += 1
            # 只保留异常类型和脱敏后的简短信息，避免把带凭据的 URL 写入日志。
            detail = redact_text(str(exc))
            raise TransientNetworkError(
                "%s %s 失败（%s）: %s"
                % (method, redact_text(url.split("?")[0]), exc.__class__.__name__, detail)
            ) from exc
        status = int(getattr(resp, "status_code", 0) or 0)
        with self._stats_lock:
            if status in (200, 401, 403, 429):
                key = "status_%d" % status
            elif status >= 500:
                key = "status_5xx"
            else:
                key = "status_other"
            self._request_stats[key] += 1
            self._request_stats["_rtt_ms"].append(
                max(0.0, (time.monotonic() - started_mono) * 1000.0)
            )
        return resp

    def request_metrics(self) -> dict:
        """返回本会话累计请求指标快照（不含 URL、Cookie 或响应内容）。"""
        with self._stats_lock:
            out = {k: int(v) for k, v in self._request_stats.items() if not k.startswith("_")}
            samples = sorted(float(v) for v in self._request_stats["_rtt_ms"])
        if samples:
            def _pct(p):
                idx = min(len(samples) - 1, max(0, int(round((len(samples) - 1) * p))))
                return round(samples[idx], 2)
            out.update({
                "rtt_samples": len(samples),
                "rtt_avg_ms": round(sum(samples) / len(samples), 2),
                "rtt_p50_ms": _pct(0.50),
                "rtt_p95_ms": _pct(0.95),
                "rtt_max_ms": round(samples[-1], 2),
            })
        else:
            out.update({
                "rtt_samples": 0, "rtt_avg_ms": None,
                "rtt_p50_ms": None, "rtt_p95_ms": None, "rtt_max_ms": None,
            })
        return out

    def get(self, url, **kwargs):
        priority = kwargs.pop("priority", PRIORITY_BACKGROUND)
        return self._request("GET", url, priority=priority, **kwargs)

    def post(self, url, **kwargs):
        priority = kwargs.pop("priority", PRIORITY_BACKGROUND)
        return self._request("POST", url, priority=priority, **kwargs)

    def bootstrap(self) -> None:
        """打开首页与初始化页，接受服务端补充的匿名 Cookie。"""
        for url in (
            "https://12306.cn/index/",
            "https://kyfw.12306.cn/otn/leftTicket/init",
        ):
            try:
                self.get(url, priority=PRIORITY_BACKGROUND)
            except TicketError:
                pass
