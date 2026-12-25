# -*- coding: utf-8 -*-
"""本地 12306 模拟靶场：标准开售 vs 极速开售（无限制模式）。

只访问 127.0.0.1 上临时启动的模拟服务，不访问真实 12306，也不读取真实账号/Cookie。
用法：
    python -B tests/sandbox_12306_turbo.py
    python -B tests/sandbox_12306_turbo.py --json sandbox_report.json
    # 多相位命中率扫描：0.8 秒库存窗口、12 个相位、每个模式各 12 次
    python -B tests/sandbox_12306_turbo.py --hit-trials 12 --hit-duration 0.8 --workers 12
"""
from __future__ import annotations

import argparse
import contextlib
import concurrent.futures
import json
import logging
import os
import random
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import login_qr as login_qr_module
import order as order_module
import query as query_module
import server_clock as server_clock_module
import session as session_module
from domain import MODE_OBSERVE, MODE_SALE, OUTCOME_ORDERED, RunnerJob, RuntimePolicy, TripTarget
from engine import AccountRunner, CommitGate, CriticalTracker
from server_clock import CST, sale_start_epoch
from state import OrderJournal

NETWORK_LATENCY = 0.025
ORDER_ID = "E_SANDBOX_20261219"


def parse_stock_window(spec: str):
    """解析库存窗口 START:END（相对开售秒，秒）。"""
    text = str(spec or "").strip()
    if ":" not in text:
        raise argparse.ArgumentTypeError("库存窗口格式应为 START:END（秒），例如 0.08:0.11")
    left, right = text.split(":", 1)
    try:
        start, end = float(left), float(right)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("库存窗口必须是数字 START:END") from exc
    if end <= start:
        raise argparse.ArgumentTypeError("库存窗口 END 必须大于 START")
    return (start, end)


def parse_latency_ms(value: str) -> float:
    try:
        number = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("延迟必须是毫秒数字") from exc
    if number < 0:
        raise argparse.ArgumentTypeError("延迟不能为负")
    return number


def make_ticket_row(*, available: bool, secret: str = "secret%2Babc",
                    waitlist_only: bool = False, presale_star: bool = False) -> str:
    fields = [""] * 40
    fields[0] = secret
    fields[2] = "5l000G1"
    fields[3] = "G1"
    fields[6] = "VNP"
    fields[7] = "AOH"
    fields[8] = "09:00"
    fields[9] = "13:28"
    fields[10] = "04:28"
    fields[11] = "Y" if available else "N"
    fields[13] = "2099-01-20"
    fields[15] = "H7"
    fields[16] = "01"
    fields[17] = "02"
    fields[21] = "0"
    fields[23] = "0"
    fields[24] = "0"
    fields[25] = "0"
    fields[26] = "0"
    fields[28] = "0"
    fields[29] = "0"
    fields[30] = "5" if available else ("*" if presale_star else "0")
    fields[31] = "2" if available else ("*" if presale_star else "0")
    fields[32] = "0"
    fields[33] = "0"
    fields[35] = "OM9"
    if waitlist_only:
        # 真实日志里无直接余票时，12306 仍可返回候补候选：
        # houbu_train_flag=1 且席别余票字段为空/0，候补席别限制为空（未满）。
        fields[37] = "1"
        fields[38] = ""
    return "|".join(fields)


class SandboxState:
    def __init__(
        self, sale_epoch: float, stock_windows, rate_limit_ordinals=(),
        *, network_latency: float = NETWORK_LATENCY, jitter: float = 0.0,
        jitter_seed=None, confirm_without_order: bool = False,
        waitlist_only: bool = False, presale_star: bool = False,
    ):
        self.sale_epoch = float(sale_epoch)
        self.stock_windows = [(float(a), float(b)) for a, b in stock_windows]
        self.rate_limit_ordinals = set(int(x) for x in rate_limit_ordinals)
        self.network_latency = max(0.0, float(network_latency))
        self.jitter = max(0.0, float(jitter))
        self.jitter_seed = jitter_seed
        self.confirm_without_order = bool(confirm_without_order)
        self.waitlist_only = bool(waitlist_only)
        self.presale_star = bool(presale_star)
        self._latency_rng = (
            random.Random(jitter_seed) if jitter_seed is not None else random.Random()
        )
        self.lock = threading.Lock()
        self.requests = []
        self.active = 0
        self.max_concurrent = 0
        self.post_sale_queries = 0
        self.query_hit_ordinal = None
        self.query_hit_at = None
        self.ordered = False
        self.confirm_count = 0
        self.timestamps = {}

    def sample_latency(self) -> float:
        """每次请求的服务端处理延迟：基准值 ± 均匀抖动（由 seed 可复现）。"""
        with self.lock:
            value = self.network_latency
            if self.jitter > 0:
                value += self._latency_rng.uniform(-self.jitter, self.jitter)
        return max(0.0005, value)

    def stock_available(self, now: float) -> bool:
        if self.ordered:
            return False
        return any(start <= now < end for start, end in self.stock_windows)


class SandboxHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        return

    @property
    def state(self) -> SandboxState:
        return self.server.state

    @property
    def base_url(self) -> str:
        return self.server.base_url

    def _read_body(self) -> bytes:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        return self.rfile.read(length) if length > 0 else b""

    def _send_bytes(self, body: bytes, status: int, content_type: str, headers=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _send_json(self, payload, status: int = 200, headers=None):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(body, status, "application/json; charset=utf-8", headers)

    def _send_html(self, text: str, status: int = 200):
        self._send_bytes(text.encode("utf-8"), status, "text/html; charset=utf-8")

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def _handle(self, method: str):
        self._read_body()
        with self.state.lock:
            self.state.active += 1
            self.state.max_concurrent = max(self.state.max_concurrent, self.state.active)
        try:
            time.sleep(self.state.sample_latency())
            now = time.time()
            parsed = urlparse(self.path)
            path = parsed.path
            status, kind = self._route(method, path, now)
            extra = {}
            if path == "/otn/leftTicket/querySandbox":
                query_params = parse_qs(parsed.query)
                extra["from_code"] = (
                    query_params.get("leftTicketDTO.from_station") or [""]
                )[0]
            with self.state.lock:
                self.state.requests.append({
                    "t": now, "method": method, "path": path,
                    "status": status, "kind": kind, **extra,
                })
        finally:
            with self.state.lock:
                self.state.active -= 1

    def _route(self, method: str, path: str, now: float):
        if path == "/otn/leftTicket/init":
            html = (
                "<!doctype html><html><script>"
                "var CLeftTicketUrl = '%s/otn/leftTicket/querySandbox';"
                "</script></html>"
            ) % self.base_url
            self._send_html(html)
            return 200, "init"
        if path == "/otn/leftTicket/querySandbox":
            return self._route_query(now)
        if path == "/otn/passengers/query":
            self._send_json({
                "status": True,
                "data": {"datas": [{"passenger_name": "张三"}]},
            })
            return 200, "contacts"
        if path == "/otn/queryOrder/queryMyOrderNoComplete":
            orders = [{"sequence_no": ORDER_ID}] if self.state.ordered else []
            self._send_json({"status": True, "data": {"orderDBList": orders}})
            return 200, "unfinished_orders"
        if path == "/otn/leftTicket/submitOrderRequest":
            with self.state.lock:
                self.state.timestamps["submit"] = now
            self._send_json({"status": True, "data": "submit ok"})
            return 200, "submit"
        if path == "/otn/confirmPassenger/initDc":
            with self.state.lock:
                self.state.timestamps["init"] = now
            self._send_html(
                "<html><script>"
                "var globalRepeatSubmitToken = 'sandbox-token';"
                "var initData = {\"key_check_isChange\":\"KEY123\","
                "\"leftTicketStr\":\"LEFT456\",\"train_location\":\"H7\","
                "\"ypInfoDetail\":\"YP789\"};"
                "</script></html>"
            )
            return 200, "initDc"
        if path == "/otn/confirmPassenger/getPassengerDTOs":
            with self.state.lock:
                self.state.timestamps["passengers"] = now
            self._send_json({
                "status": True,
                "data": {"normal_passengers": [{
                    "passenger_name": "张三",
                    "passenger_id_type_code": "1",
                    "passenger_id_no": "110101199001010000",
                    "phone_no": "13800000000",
                    "mobile_no": "13800000000",
                    "allEncStr": "ENC",
                    "passenger_type": "1",
                }]},
            })
            return 200, "passengers"
        if path == "/otn/confirmPassenger/checkOrderInfo":
            with self.state.lock:
                self.state.timestamps["check"] = now
            self._send_json({
                "status": True,
                "data": {"submitStatus": True, "isCheckOrderInfo": "Y"},
            })
            return 200, "check"
        if path == "/otn/confirmPassenger/getQueueCount":
            with self.state.lock:
                self.state.timestamps["queue"] = now
            self._send_json({
                "status": True,
                "data": {"countT": "0", "ticketCount": "1"},
            })
            return 200, "queue"
        if path == "/otn/confirmPassenger/confirmSingleForQueue":
            with self.state.lock:
                self.state.timestamps["confirm"] = now
                self.state.confirm_count += 1
                if not self.state.confirm_without_order:
                    self.state.ordered = True
                    self.state.timestamps["ordered"] = now
            self._send_json({"status": True, "data": {"submitStatus": True}})
            return 200, "confirm"
        if path == "/otn/confirmPassenger/queryOrderWaitTime":
            self._send_json({
                "status": True,
                "data": (
                    {"orderId": ORDER_ID} if self.state.ordered
                    else ({"waitTime": 1} if self.state.confirm_without_order else {"waitTime": 0})
                ),
            })
            return 200, "wait_order"
        self._send_json({"status": False, "messages": ["sandbox: unknown endpoint"]}, 404)
        return 404, "unknown"

    def _route_query(self, now: float):
        with self.state.lock:
            sale_epoch = self.state.sale_epoch
            ordinal = None
            if now >= sale_epoch:
                self.state.post_sale_queries += 1
                ordinal = self.state.post_sale_queries
                rate_limited = ordinal in self.state.rate_limit_ordinals
            else:
                rate_limited = False
        if rate_limited:
            self._send_json(
                {"status": False, "messages": ["sandbox: too many requests"]},
                status=429, headers={"Retry-After": "1"},
            )
            return 429, "query_rate_limited"
        available = self.state.stock_available(now)
        if available:
            with self.state.lock:
                if self.state.query_hit_at is None:
                    self.state.query_hit_at = now
                    self.state.query_hit_ordinal = ordinal
        row = make_ticket_row(
            available=available, waitlist_only=self.state.waitlist_only,
            presale_star=(self.state.presale_star and now < sale_epoch),
        )
        self._send_json({
            "status": True,
            "data": {"result": [row], "c_url": "", "flag": "1"},
        })
        return 200, "query_ticket" if available else "query_empty"


class SandboxServer:
    def __init__(self, state: SandboxState):
        self.state = state
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), SandboxHandler)
        self.httpd.state = state
        self.httpd.daemon_threads = True
        self.httpd.base_url = "http://127.0.0.1:%d" % self.httpd.server_address[1]
        self.base_url = self.httpd.base_url
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3.0)


@contextlib.contextmanager
def patched_railway_endpoints(base_url: str):
    def fake_bootstrap(self):
        self.get(base_url + "/otn/leftTicket/init", priority="background")

    values = {
        (query_module, "INIT_URL"): base_url + "/otn/leftTicket/init",
        (order_module, "SUBMIT_URL"): base_url + "/otn/leftTicket/submitOrderRequest",
        (order_module, "INIT_DC_URL"): base_url + "/otn/confirmPassenger/initDc",
        (order_module, "PASSENGERS_URL"): base_url + "/otn/confirmPassenger/getPassengerDTOs",
        (order_module, "CHECK_URL"): base_url + "/otn/confirmPassenger/checkOrderInfo",
        (order_module, "QUEUE_URL"): base_url + "/otn/confirmPassenger/getQueueCount",
        (order_module, "CONFIRM_URL"): base_url + "/otn/confirmPassenger/confirmSingleForQueue",
        (order_module, "WAIT_URL"): base_url + "/otn/confirmPassenger/queryOrderWaitTime",
        (order_module, "RESULT_URL"): base_url + "/otn/confirmPassenger/resultOrderForDcQueue",
        (order_module, "ORDER_CACHE_URL"): base_url + "/otn/queryOrder/queryMyOrderNoComplete",
        (server_clock_module, "CLOCK_SYNC_URL"): base_url + "/otn/leftTicket/init",
        (login_qr_module, "PASSENGER_API"): base_url + "/otn/passengers/query",
    }
    stack = contextlib.ExitStack()
    try:
        for (module, name), value in values.items():
            stack.enter_context(patch.object(module, name, value))
        stack.enter_context(patch.object(session_module.RailSession, "bootstrap", fake_bootstrap))
        yield
    finally:
        stack.close()


class SilentNotifier:
    def send(self, title, text):
        return True


def run_case(name: str, *, turbo: bool, stock_windows, rate_limit_ordinals=(),
             max_retry: int, sale_offset: float = 19.0, lead: float = 2.0,
             window: float = 6.0, order_wait_timeout: float = 12.0,
             multi_route: bool = False, sale_interval=None, observe_only: bool = False,
             network_latency: float = NETWORK_LATENCY, jitter: float = 0.0,
             jitter_seed=None, confirm_without_order: bool = False,
             waitlist_only: bool = False, presale_star: bool = False):
    now = time.time()
    sale_wall = now + sale_offset
    sale_dt = datetime.fromtimestamp(sale_wall, CST)
    target = TripTarget(
        "北京南", "上海虹桥", "VNP", "AOH", "2099-01-20",
        trains=("G1",), seats=("二等座",), passengers=("张三",),
        max_retry=max_retry,
        sale_date=sale_dt.strftime("%Y-%m-%d"),
        sale_time=sale_dt.strftime("%H:%M:%S"),
        from_options=(
            (("北京南", "VNP"), ("北京西", "BXP")) if multi_route else ()
        ),
    )
    sale_epoch = sale_start_epoch(target)
    state = SandboxState(
        sale_epoch,
        [(sale_epoch + a, sale_epoch + b) for a, b in stock_windows],
        rate_limit_ordinals,
        network_latency=network_latency, jitter=jitter, jitter_seed=jitter_seed,
        confirm_without_order=confirm_without_order,
        waitlist_only=waitlist_only, presale_star=presale_star,
    )
    effective_interval = (
        float(sale_interval) if sale_interval is not None
        else (0.3 if turbo else 3.0)
    )
    policy = RuntimePolicy(
        poll_interval=4.0, jitter=0.8, transaction_gap=0.3,
        order_wait_timeout=order_wait_timeout,
        sale_interval=effective_interval,
        sale_lead_seconds=lead, sale_window_seconds=window,
        turbo_sale=turbo, turbo_transaction_gap=0.05,
    )
    started_wall = time.time()
    with tempfile.TemporaryDirectory() as tmpdir, SandboxServer(state) as srv, \
            patched_railway_endpoints(srv.base_url):
        journal = OrderJournal(os.path.join(tmpdir, "orders.db"))
        job = RunnerJob(
            "沙盘账号", "sandbox-cookie", target,
            MODE_OBSERVE if observe_only else MODE_SALE,
        )
        runner = AccountRunner(
            job, policy, SilentNotifier(), journal, CommitGate(True),
            CriticalTracker(), threading.Event(),
        )
        outcome = runner.run()
        finished_wall = time.time()
        timeline = list(runner.timeline.events)

    requests = state.requests
    query_requests = [r for r in requests if r["path"] == "/otn/leftTicket/querySandbox"]
    post_sale_queries = [r for r in query_requests if r["t"] >= sale_epoch]
    first_post_sale_query_delay = (
        post_sale_queries[0]["t"] - sale_epoch if post_sale_queries else None
    )
    order_latency_ms = None
    if state.query_hit_at is not None and "confirm" in state.timestamps:
        order_latency_ms = (state.timestamps["confirm"] - state.query_hit_at) * 1000.0
    first_429 = next((r for r in requests if r["status"] == 429), None)
    after_429_delay = None
    inflight_after_429 = None
    if first_429 is not None:
        # 4 连接探测时，429 之前已在途的只读探测可能仍在几十毫秒内返回，属于已发出请求；
        # 这里统计 429 后 0.2s 外真正的新请求，验证后续调度已停止并进入退避。
        inflight_after_429 = len([
            r for r in requests
            if first_429["t"] < r["t"] <= first_429["t"] + 0.2
        ])
        later = sorted(
            (r for r in requests if r["t"] > first_429["t"] + 0.2),
            key=lambda r: r["t"],
        )
        if later:
            after_429_delay = later[0]["t"] - first_429["t"]
    path_counts = {}
    for item in requests:
        key = item["path"].rsplit("/", 1)[-1]
        path_counts[key] = path_counts.get(key, 0) + 1
    def _event(name):
        return next((e for e in timeline if e["event"] == name), None)
    coarse_event = _event("clock_sync_done")
    precise_event = _event("clock_precise_done")
    burst_start_event = _event("boundary_burst_start")
    burst_hit_event = _event("boundary_burst_hit")
    burst_done_event = _event("boundary_burst_done")
    coarse_fields = (coarse_event or {}).get("fields") or {}
    precise_fields = (precise_event or {}).get("fields") or {}
    burst_hit_fields = (burst_hit_event or {}).get("fields") or {}
    burst_done_fields = (burst_done_event or {}).get("fields") or {}

    result = {
        "name": name,
        "turbo": turbo,
        "sale_interval": effective_interval,
        "multi_route": bool(multi_route),
        "stock_windows_s": [[float(a), float(b)] for a, b in stock_windows],
        "network_latency_ms": round(float(network_latency) * 1000.0, 2),
        "jitter_ms": round(float(jitter) * 1000.0, 2),
        "jitter_seed": jitter_seed,
        "outcome": outcome.kind,
        "order_id": outcome.order_ids[0] if outcome.order_ids else None,
        "sale_epoch": sale_epoch,
        "started_wall": started_wall,
        "finished_wall": finished_wall,
        "first_post_sale_query_delay_ms": (
            first_post_sale_query_delay * 1000.0 if first_post_sale_query_delay is not None else None
        ),
        "post_sale_query_count": len(post_sale_queries),
        "query_hit_ordinal": state.query_hit_ordinal,
        "query_hit_delay_ms": (
            (state.query_hit_at - sale_epoch) * 1000.0 if state.query_hit_at is not None else None
        ),
        "order_latency_ms": order_latency_ms,
        "confirm_count": state.confirm_count,
        "confirm_without_order": bool(confirm_without_order),
        "waitlist_only": bool(waitlist_only),
        "presale_star": bool(presale_star),
        "waitlist_notice_count": sum(1 for e in timeline if e.get("event") == "waitlist_notice"),
        "max_concurrent_requests": state.max_concurrent,
        "after_429_delay_s": after_429_delay,
        "inflight_after_429": inflight_after_429,
        "request_count": len(requests),
        "path_counts": path_counts,
        "clock_offset_s": float(getattr(runner.clock, "offset", 0.0) or 0.0),
        "clock_rtt_s": float(getattr(runner.clock, "roundtrip", 0.0) or 0.0),
        "clock_precise": bool(getattr(runner.clock, "precise", False)),
        "clock_coarse_offset_s": coarse_fields.get("offset"),
        "clock_coarse_uncertainty_s": coarse_fields.get("uncertainty"),
        "clock_precise_offset_s": precise_fields.get("offset"),
        "clock_precise_gap_ms": precise_fields.get("gap_ms"),
        "clock_precise_rtt_ms": precise_fields.get("rtt_ms"),
        "clock_precise_uncertainty_s": precise_fields.get("uncertainty"),
        "clock_precise_samples": precise_fields.get("samples"),
        "boundary_burst_started": burst_start_event is not None,
        "boundary_burst_hit": burst_hit_event is not None,
        "boundary_burst_slot": burst_hit_fields.get("slot"),
        "boundary_burst_probe_index": burst_hit_fields.get("probe_index"),
        "boundary_burst_probes_started": (
            burst_hit_fields.get("probes_started")
            if burst_hit_event is not None else burst_done_fields.get("probes")
        ),
        "request_log": [
            {
                "path": item["path"].rsplit("/", 1)[-1],
                "offset_ms": (item["t"] - sale_epoch) * 1000.0,
                "status": item["status"],
                "from_code": item.get("from_code", ""),
            }
            for item in requests
        ],
        "timeline_events": [
            e["event"] for e in timeline
            if e["event"].startswith(("sprint", "clock_", "boundary_"))
        ],
    }
    return result


CASES = [
    dict(
        name="A1_标准节奏_释放抖动", turbo=False,
        stock_windows=[(1.0, 2.0)], max_retry=3,
    ),
    dict(
        name="A2_极速开售_释放抖动", turbo=True,
        stock_windows=[(1.0, 2.0)], max_retry=12,
    ),
    dict(
        name="D_极速双站点_0.2秒_释放抖动", turbo=True,
        stock_windows=[(1.0, 2.0)], max_retry=16,
        multi_route=True, sale_interval=0.2,
    ),
    dict(
        name="E_极速双站点_0.1秒_释放抖动", turbo=True,
        stock_windows=[(1.0, 2.0)], max_retry=24,
        multi_route=True, sale_interval=0.1,
    ),
    dict(
        name="B1_标准节奏_首查命中", turbo=False,
        stock_windows=[(-1.0, 12.0)], max_retry=6,
    ),
    dict(
        name="B2_极速开售_首查命中", turbo=True,
        stock_windows=[(-1.0, 12.0)], max_retry=6,
    ),
    dict(
        name="C_极速开售_第2次查询429退避", turbo=True,
        stock_windows=[(1.0, 12.0)], rate_limit_ordinals=(2,), max_retry=20,
        order_wait_timeout=15.0,
    ),
    # 以下场景由 2026-12-21 真实运行日志抽象而来；只保留状态机语义，
    # 不使用真实账号/订单号/车次隐私数据。发现原日志判断有误时，同步修正这里。
    dict(
        name="R1_真实1221_区间零票额_开售后直接无票", turbo=True,
        stock_windows=[], max_retry=8,
    ),
    dict(
        name="R2_真实1221_确认占座后超时_UNKNOWN", turbo=True,
        stock_windows=[(0.05, 12.0)], max_retry=8,
        confirm_without_order=True, order_wait_timeout=1.2,
    ),
    dict(
        name="R3_真实1221_候补候选_仅提示不自动提交", turbo=True,
        stock_windows=[], waitlist_only=True, max_retry=8, window=5.0,
    ),
    dict(
        name="R4_真实1221_开售前星号_开售后无票", turbo=True,
        stock_windows=[], presale_star=True, max_retry=8, window=4.0,
    ),
    dict(
        name="R5_真实1222_边界未命中后轮询命中成功", turbo=True,
        stock_windows=[(0.75, 12.0)], max_retry=12,
    ),
    dict(
        name="R6_真实1222_边界探测命中成功", turbo=True,
        stock_windows=[(0.05, 12.0)], max_retry=12,
    ),
]


def run_hit_rate_batch(
    phases: int, duration: float, repeats: int, workers: int, json_path: str,
    network_latency: float = NETWORK_LATENCY, jitter: float = 0.0, jitter_seed: int = 0,
):
    """按释放相位扫描：每个相位分别跑标准/极速，统计命中率（独立子进程隔离模块级 URL 补丁）。"""
    phases = max(1, int(phases))
    repeats = max(1, int(repeats))
    tasks = []
    for mode in ("baseline", "turbo"):
        for repeat in range(repeats):
            for index in range(phases):
                start = round(index * 3.0 / phases, 4)
                tasks.append({
                    "mode": mode, "repeat": repeat, "phase": start,
                    "duration": float(duration),
                    "network_latency": float(network_latency),
                    "jitter": float(jitter),
                    "jitter_seed": int(jitter_seed) + repeat * 1000 + index
                    + (0 if mode == "baseline" else 100000),
                })

    def _run_one(task):
        fd, out_path = tempfile.mkstemp(prefix="sandbox_trial_", suffix=".json")
        os.close(fd)
        cmd = [
            sys.executable, "-B", os.path.abspath(__file__),
            "--single-json", out_path,
            "--single-mode", task["mode"],
            "--stock-start", str(task["phase"]),
            "--stock-duration", str(task["duration"]),
            "--latency-ms", str(task["network_latency"] * 1000.0),
            "--jitter-ms", str(task["jitter"] * 1000.0),
            "--jitter-seed", str(task["jitter_seed"]),
        ]
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        try:
            completed = subprocess.run(
                cmd, cwd=ROOT, env=env, capture_output=True, text=True, timeout=120,
            )
            if completed.returncode != 0:
                raise RuntimeError(
                    "trial failed mode=%s phase=%s: %s"
                    % (task["mode"], task["phase"], (completed.stderr or "")[-400:])
                )
            with open(out_path, "r", encoding="utf-8") as fh:
                result = json.load(fh)
        finally:
            try:
                os.remove(out_path)
            except OSError:
                pass
        result["mode"] = task["mode"]
        result["repeat"] = task["repeat"]
        result["phase"] = task["phase"]
        result["duration"] = task["duration"]
        return result

    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, int(workers))) as pool:
        futures = [pool.submit(_run_one, task) for task in tasks]
        for future in concurrent.futures.as_completed(futures):
            result = future.result()
            results.append(result)
            print(
                "trial mode=%-8s phase=%.3f outcome=%-9s hit=%s order_ms=%s"
                % (
                    result["mode"], result["phase"], result["outcome"],
                    result["query_hit_ordinal"],
                    "%.1f" % result["order_latency_ms"]
                    if result["order_latency_ms"] is not None else "-",
                ),
                flush=True,
            )
    results.sort(key=lambda item: (item["mode"], item["repeat"], item["phase"]))
    summary = {}
    for mode in ("baseline", "turbo"):
        rows = [r for r in results if r["mode"] == mode]
        hits = [r for r in rows if r["outcome"] == "ordered"]
        order_latencies = [
            r["order_latency_ms"] for r in hits if r["order_latency_ms"] is not None
        ]
        summary[mode] = {
            "trials": len(rows),
            "hits": len(hits),
            "hit_rate": len(hits) / len(rows) if rows else 0.0,
            "avg_order_latency_ms": (
                statistics.mean(order_latencies) if order_latencies else None
            ),
            "avg_hit_delay_ms": (
                statistics.mean(r["query_hit_delay_ms"] for r in hits)
                if hits else None
            ),
        }
    report = {
        "experiment": "库存释放相位扫描",
        "duration_s": float(duration),
        "network_latency_ms": round(float(network_latency) * 1000.0, 2),
        "jitter_ms": round(float(jitter) * 1000.0, 2),
        "jitter_seed": int(jitter_seed),
        "phases": phases,
        "repeats": repeats,
        "summary": summary,
        "trials": results,
    }
    print("== 命中率汇总 ==", flush=True)
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
    if json_path:
        with open(json_path, "w", encoding="utf-8") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=2)
    return 0


def _coerce_window(item):
    if isinstance(item, (tuple, list)) and len(item) >= 2:
        start, end = float(item[0]), float(item[1])
        if end <= start:
            raise ValueError("库存窗口 END 必须大于 START")
        return (start, end)
    return parse_stock_window(str(item))


def load_stock_windows(specs=None, file_path: str = ""):
    """读取库存窗口列表：--stock-window START:END 可重复，或 --stock-window-file JSON/逐行。"""
    windows = [_coerce_window(item) for item in (specs or [])]
    if file_path:
        with open(file_path, "r", encoding="utf-8") as fh:
            text = fh.read()
        stripped = text.strip()
        parsed = False
        if stripped.startswith(("[", "{")):
            try:
                data = json.loads(stripped)
                if isinstance(data, dict):
                    data = data.get("windows") or data.get("stock_windows") or []
                for item in data:
                    if isinstance(item, dict):
                        start = float(item.get("start", item.get("start_s")))
                        end = float(item.get("end", item.get("end_s")))
                        windows.append(_coerce_window((start, end)))
                    else:
                        windows.append(_coerce_window(item))
                parsed = True
            except Exception:
                parsed = False
        if not parsed:
            for line in stripped.splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if ":" in line:
                    windows.append(parse_stock_window(line))
                else:
                    parts = line.split()
                    if len(parts) >= 2:
                        windows.append(_coerce_window((float(parts[0]), float(parts[1]))))
    # 去重并保持顺序
    unique = []
    for item in windows:
        if item not in unique:
            unique.append(item)
    return unique


def run_window_batch(
    windows, trials: int, repeats: int, workers: int, json_path: str,
    network_latency: float = NETWORK_LATENCY, jitter: float = 0.0, jitter_seed: int = 0,
):
    """按给定库存窗口分布批量实验：每个模式 trials×repeats 次，窗口循环采样。"""
    if not windows:
        raise ValueError("至少需要一个库存窗口")
    trials = max(1, int(trials))
    repeats = max(1, int(repeats))
    tasks = []
    for mode in ("baseline", "turbo"):
        for repeat in range(repeats):
            for index in range(trials):
                start, end = windows[(index + repeat) % len(windows)]
                tasks.append({
                    "mode": mode, "repeat": repeat, "trial_index": index,
                    "phase": float(start), "end": float(end),
                    "duration": float(end - start),
                    "network_latency": float(network_latency),
                    "jitter": float(jitter),
                    "jitter_seed": int(jitter_seed) + repeat * 1000 + index
                    + (0 if mode == "baseline" else 100000),
                })

    def _run_one(task):
        fd, out_path = tempfile.mkstemp(prefix="sandbox_window_", suffix=".json")
        os.close(fd)
        cmd = [
            sys.executable, "-B", os.path.abspath(__file__),
            "--single-json", out_path,
            "--single-mode", task["mode"],
            "--stock-start", str(task["phase"]),
            "--stock-duration", str(task["duration"]),
            "--latency-ms", str(task["network_latency"] * 1000.0),
            "--jitter-ms", str(task["jitter"] * 1000.0),
            "--jitter-seed", str(task["jitter_seed"]),
        ]
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        try:
            completed = subprocess.run(
                cmd, cwd=ROOT, env=env, capture_output=True, text=True, timeout=120,
            )
            if completed.returncode != 0:
                raise RuntimeError(
                    "trial failed mode=%s window=%.3f:%.3f: %s"
                    % (task["mode"], task["phase"], task["end"], (completed.stderr or "")[-400:])
                )
            with open(out_path, "r", encoding="utf-8") as fh:
                result = json.load(fh)
        finally:
            try:
                os.remove(out_path)
            except OSError:
                pass
        result.update({
            "mode": task["mode"], "repeat": task["repeat"],
            "trial_index": task["trial_index"], "phase": task["phase"],
            "end": task["end"], "duration": task["duration"],
        })
        return result

    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, int(workers))) as pool:
        futures = [pool.submit(_run_one, task) for task in tasks]
        for future in concurrent.futures.as_completed(futures):
            result = future.result()
            results.append(result)
            print(
                "trial mode=%-8s win=[%.3f,%.3f] outcome=%-9s hit=%s order_ms=%s"
                % (
                    result["mode"], result["phase"], result["end"], result["outcome"],
                    result["query_hit_ordinal"],
                    "%.1f" % result["order_latency_ms"]
                    if result["order_latency_ms"] is not None else "-",
                ),
                flush=True,
            )
    results.sort(key=lambda item: (item["mode"], item["repeat"], item["trial_index"]))
    summary = {}
    for mode in ("baseline", "turbo"):
        rows = [r for r in results if r["mode"] == mode]
        hits = [r for r in rows if r["outcome"] == "ordered"]
        latencies = [
            r["order_latency_ms"] for r in hits if r["order_latency_ms"] is not None
        ]
        summary[mode] = {
            "trials": len(rows), "hits": len(hits),
            "hit_rate": len(hits) / len(rows) if rows else 0.0,
            "avg_order_latency_ms": statistics.mean(latencies) if latencies else None,
            "avg_hit_delay_ms": (
                statistics.mean(r["query_hit_delay_ms"] for r in hits)
                if hits else None
            ),
        }
    report = {
        "experiment": "库存窗口分布批量实验",
        "windows_s": [[float(a), float(b)] for a, b in windows],
        "trials_per_mode": trials,
        "repeats": repeats,
        "network_latency_ms": round(float(network_latency) * 1000.0, 2),
        "jitter_ms": round(float(jitter) * 1000.0, 2),
        "jitter_seed": int(jitter_seed),
        "summary": summary,
        "trials": results,
    }
    print("== 库存窗口分布汇总 ==", flush=True)
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
    if json_path:
        with open(json_path, "w", encoding="utf-8") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=2)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", default="", help="将结果写入 JSON 文件")
    parser.add_argument("--only", default="", help="只运行名称包含该子串的场景")
    parser.add_argument("--hit-trials", type=int, default=0,
                        help="释放相位扫描：每个模式的相位数量（>0 启用批量命中率实验）")
    parser.add_argument("--hit-duration", type=float, default=0.8,
                        help="批量实验的库存可售窗口时长（秒，默认 0.8）")
    parser.add_argument("--hit-repeats", type=int, default=1, help="每个相位重复次数")
    parser.add_argument("--workers", type=int, default=8, help="批量实验并发子进程数")
    parser.add_argument("--latency-ms", type=parse_latency_ms, default=25.0,
                        help="模拟服务端处理延迟 ms（真实 RTT 另含本机开销，默认 25）")
    parser.add_argument("--jitter-ms", type=parse_latency_ms, default=0.0,
                        help="每次请求处理延迟的 ± 均匀抖动 ms（默认 0）")
    parser.add_argument("--jitter-seed", type=int, default=0,
                        help="抖动随机种子（可复现，默认 0）")
    parser.add_argument("--stock-window", action="append", default=[],
                        type=parse_stock_window, metavar="START:END",
                        help="库存窗口（相对开售秒），可重复传入，例如 0.08:0.11")
    parser.add_argument("--stock-window-file", default="",
                        help="库存窗口文件：JSON [[start,end],...] 或每行 START:END")
    parser.add_argument("--window-trials", type=int, default=0,
                        help="按 --stock-window 分布批量实验：每个模式试验次数（>0 启用）")
    parser.add_argument("--single-json", default="", help=argparse.SUPPRESS)
    parser.add_argument("--single-mode", choices=("baseline", "turbo"), default="turbo",
                        help=argparse.SUPPRESS)
    parser.add_argument("--stock-start", type=float, default=1.0, help=argparse.SUPPRESS)
    parser.add_argument("--stock-duration", type=float, default=0.8, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    logging.disable(logging.CRITICAL)
    latency_s = args.latency_ms / 1000.0
    jitter_s = args.jitter_ms / 1000.0
    if args.single_json:
        result = run_case(
            name="phase_%.3f_%s" % (args.stock_start, args.single_mode),
            turbo=(args.single_mode == "turbo"),
            stock_windows=[(args.stock_start, args.stock_start + args.stock_duration)],
            max_retry=16 if args.single_mode == "turbo" else 3,
            sale_offset=19.0, lead=2.0, window=8.0, order_wait_timeout=12.0,
            network_latency=latency_s, jitter=jitter_s, jitter_seed=args.jitter_seed,
        )
        with open(args.single_json, "w", encoding="utf-8") as fh:
            json.dump(result, fh, ensure_ascii=False)
        return 0
    if args.window_trials > 0:
        try:
            windows = load_stock_windows(args.stock_window, args.stock_window_file)
        except (OSError, ValueError, argparse.ArgumentTypeError) as exc:
            parser.error("库存窗口参数无效：%s" % exc)
        if not windows:
            parser.error("--window-trials 需要至少一个 --stock-window START:END 或 --stock-window-file")
        return run_window_batch(
            windows, args.window_trials, args.hit_repeats, args.workers, args.json,
            network_latency=latency_s, jitter=jitter_s, jitter_seed=args.jitter_seed,
        )
    if args.hit_trials > 0:
        return run_hit_rate_batch(
            args.hit_trials, args.hit_duration, args.hit_repeats, args.workers, args.json,
            network_latency=latency_s, jitter=jitter_s, jitter_seed=args.jitter_seed,
        )
    results = []
    for case in CASES:
        if args.only and args.only not in case["name"]:
            continue
        print("== 运行：%s ==" % case["name"], flush=True)
        case_params = dict(case)
        case_params.update({
            "network_latency": latency_s, "jitter": jitter_s,
            "jitter_seed": args.jitter_seed,
        })
        result = run_case(**case_params)
        results.append(result)
        print(json.dumps(result, ensure_ascii=False, indent=2), flush=True)
    if args.json:
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump(results, fh, ensure_ascii=False, indent=2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
