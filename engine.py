# -*- coding: utf-8 -*-
"""共享执行引擎：轮询退避、交易状态机、提交闸门与订单核对。"""
from __future__ import annotations

import logging
import random
import threading
import time
from typing import Callable, Optional

from domain import (
    MODE_BUY, MODE_SALE, MODE_VALIDATE, MODE_WATCH, OUTCOME_AUTH, OUTCOME_ERROR,
    OUTCOME_EXHAUSTED, OUTCOME_ORDERED, OUTCOME_RETRYABLE, OUTCOME_STOPPED,
    OUTCOME_UNCERTAIN, OUTCOME_VALIDATED, RouteOption, RunOutcome, RunnerJob, RuntimePolicy,
    SUCCESS_STOP_ALL, SUCCESS_STOP_GROUP, SUCCESS_STOP_NONE, SUCCESS_STOP_POLICIES,
)
from errors import (
    AuthExpired, BusinessRejected, EndpointUnavailable, OrderDeadlineExceeded,
    OrderUncertain, PassengerMatchError, ProtocolChanged, QueueEndedWithoutOrder,
    RateLimited, TicketError, TransientNetworkError,
)
from logging_utils import account_prefix, redact_text
from order import (
    build_passenger_strings, check_order, confirm, init_dc, list_passengers,
    match_passengers, query_unfinished_ids, queue_count, submit_request, wait_order,
)
from query import discover_query_path, pick, query, resolve_query_url, ticket_row_key
from session import RailSession
from server_clock import ServerClock, format_china_time, sale_start_epoch
from state import (
    OrderJournal, OrderRun, PHASE_CHECKED, PHASE_CONFIRM_SENT, PHASE_ORDERED,
    PHASE_PREPARING, PHASE_QUEUED, PHASE_RETRYABLE_FAILED, PHASE_SUBMITTED,
    PHASE_TOKEN_READY, PHASE_UNKNOWN, PHASE_VALIDATED, PHASE_WAIT_ORDER,
)

from domain import SEAT_CODE

logger = logging.getLogger("ticket12306.engine")


def route_train_text(target) -> str:
    trains = ",".join(target.trains) if target.trains else "车次按排序"
    return "%s，%s" % (trains, "/".join(target.seats))


def _outcome_status_text(outcome: RunOutcome) -> str:
    return {
        OUTCOME_ORDERED: "已下单",
        OUTCOME_UNCERTAIN: "待核对",
        OUTCOME_VALIDATED: "验证通过",
        OUTCOME_STOPPED: "已停止",
        OUTCOME_AUTH: "登录失效",
        OUTCOME_EXHAUSTED: "达到上限",
        OUTCOME_ERROR: "异常",
    }.get(outcome.kind, outcome.kind)


class CommitGate:
    """多账号提交闸门。

    stop_on_success=True 时，同一时刻只允许一个账号处于确认占座/等待分配阶段。
    另外，启动时发现的未决订单会登记为 pending recovery，在核对完成前不允许
    任何账号进入确认占座。
    """

    def __init__(self, enabled: bool = True, max_orders: int = 1):
        self.enabled = bool(enabled)
        self.max_orders = max(1, int(max_orders))
        self._lock = threading.Lock()
        self._state = "open" if self.enabled else "disabled"
        self._owner: Optional[str] = None
        self._pending_recoveries: set[str] = set()
        self._ordered = 0

    @property
    def status(self) -> str:
        with self._lock:
            return self._state

    def pending_recovery_count(self) -> int:
        with self._lock:
            return len(self._pending_recoveries)

    def add_pending_recovery(self, key: str) -> None:
        if not self.enabled:
            return
        with self._lock:
            self._pending_recoveries.add(key)

    def remove_pending_recovery(self, key: str) -> None:
        if not self.enabled:
            return
        with self._lock:
            self._pending_recoveries.discard(key)

    def acquire(self, account: str) -> bool:
        if not self.enabled:
            return True
        with self._lock:
            if (
                self._state == "open" and not self._pending_recoveries
                and self._ordered < self.max_orders
            ):
                self._state = "committing"
                self._owner = account
                return True
            return False

    def release(self, account: str) -> None:
        if not self.enabled:
            return
        with self._lock:
            if self._state == "committing" and self._owner == account:
                self._state = "open"
                self._owner = None

    def mark_unknown(self, account: str) -> None:
        if not self.enabled:
            return
        with self._lock:
            if self._state in ("open", "committing", "unknown") and self._owner in (None, account):
                self._state = "unknown"
                self._owner = account

    def mark_ordered(self, account: str) -> None:
        if not self.enabled:
            return
        with self._lock:
            if self._state in ("open", "committing", "unknown") and self._owner in (None, account):
                self._ordered += 1
                if self._ordered >= self.max_orders:
                    self._state = "won"
                    self._owner = account
                else:
                    self._state = "open"
                    self._owner = None

    @property
    def ordered_count(self) -> int:
        with self._lock:
            return self._ordered


class CompositeCommitGate:
    """把组内闸门与全局订单预算闸门组合成一个闸门接口。"""

    def __init__(self, *gates):
        self.gates = [gate for gate in gates if gate is not None]

    @property
    def enabled(self) -> bool:
        return any(gate.enabled for gate in self.gates)

    @property
    def status(self) -> str:
        states = [gate.status for gate in self.gates if gate.enabled]
        for state in ("unknown", "won", "committing"):
            if state in states:
                return state
        return "open" if states else "disabled"

    def pending_recovery_count(self) -> int:
        return sum(gate.pending_recovery_count() for gate in self.gates if gate.enabled)

    def add_pending_recovery(self, key: str) -> None:
        for gate in self.gates:
            if gate.enabled:
                gate.add_pending_recovery(key)

    def remove_pending_recovery(self, key: str) -> None:
        for gate in self.gates:
            if gate.enabled:
                gate.remove_pending_recovery(key)

    def acquire(self, account: str) -> bool:
        acquired = []
        for gate in self.gates:
            if not gate.enabled:
                continue
            if not gate.acquire(account):
                for previous in reversed(acquired):
                    previous.release(account)
                return False
            acquired.append(gate)
        return True

    def release(self, account: str) -> None:
        for gate in self.gates:
            gate.release(account)

    def mark_unknown(self, account: str) -> None:
        for gate in self.gates:
            gate.mark_unknown(account)

    def mark_ordered(self, account: str) -> None:
        for gate in self.gates:
            gate.mark_ordered(account)


class JobStopControl:
    """单账号停止事件 + 组内共享停止事件；set() 仍表示整组停止。"""

    def __init__(self, group_event: threading.Event, job_event: Optional[threading.Event] = None):
        self._group = group_event
        self._job = job_event or threading.Event()

    def set(self) -> None:
        self._group.set()

    def is_set(self) -> bool:
        return self._group.is_set() or self._job.is_set()

    def wait(self, timeout: Optional[float] = None) -> bool:
        if self.is_set():
            return True
        if timeout is None:
            while not self.is_set():
                self._job.wait(0.05)
            return True
        deadline = time.monotonic() + max(0.0, float(timeout))
        while not self.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            self._job.wait(min(0.05, remaining))
        return True

    @property
    def personal_stopped(self) -> bool:
        return self._job.is_set() and not self._group.is_set()


class CriticalTracker:
    def __init__(self):
        self._lock = threading.Lock()
        self._depth = 0

    def enter(self) -> None:
        with self._lock:
            self._depth += 1

    def exit(self) -> None:
        with self._lock:
            self._depth = max(0, self._depth - 1)

    def active(self) -> int:
        with self._lock:
            return self._depth


class AccountRunner:
    """单账号、单行程的执行器。"""

    def __init__(
        self,
        job: RunnerJob,
        policy: RuntimePolicy,
        notifier,
        journal: OrderJournal,
        gate: CommitGate,
        critical: CriticalTracker,
        stop_event: threading.Event,
        *,
        session_factory: Optional[Callable[[str], RailSession]] = None,
        clock: Optional[ServerClock] = None,
        on_status: Optional[Callable[[RunnerJob, str, str], None]] = None,
    ):
        self.job = job
        self.policy = policy
        self.notifier = notifier
        self.journal = journal
        self.gate = gate
        self.critical = critical
        self.stop_event = stop_event
        if session_factory is None:
            session_factory = lambda cookie: RailSession(
                cookie,
                background_interval=self.policy.poll_interval * 0.6,
                transaction_interval=self.policy.transaction_gap,
            )
        self.session_factory = session_factory
        self.clock = clock or ServerClock()
        self.on_status = on_status
        self._sale_epoch: Optional[float] = None
        self._sale_start_logged = False
        self._sale_end_logged = False
        self.account = job.account_name
        self.target = job.target
        self.mode = job.mode
        self._recovery_key = "recovery:" + job.job_id

    def _log(self, level: int, message: str, *args) -> None:
        logger.log(level, message, *args, extra={"account": account_prefix(self.account)})

    def _emit_status(self, state: str, detail: str = "") -> None:
        if self.on_status is None:
            return
        try:
            self.on_status(self.job, state, detail)
        except Exception:
            logger.debug("状态回调异常", exc_info=True)

    def run(self) -> RunOutcome:
        if self.mode in (MODE_BUY, MODE_VALIDATE, MODE_SALE) and not self.target.passengers:
            self._log(logging.ERROR, "下单任务未配置乘车人，任务未启动")
            self.gate.remove_pending_recovery(self._recovery_key)
            return RunOutcome(OUTCOME_ERROR, message="未配置乘车人")
        self._emit_status("准备中", "初始化会话")

        sess = None
        unresolved = None
        if self.mode in (MODE_BUY, MODE_VALIDATE, MODE_SALE):
            unresolved = self.journal.latest_unresolved_for_account(self.account)
            if unresolved is not None:
                self._log(
                    logging.WARNING,
                    "发现待核对的订单记录 #%s（阶段 %s），先核对12306未完成订单，不开启新下单",
                    unresolved.id, unresolved.phase,
                )
        try:
            sess = self.session_factory(self.job.cookie)
            sess.bootstrap()
            if unresolved is not None:
                self._emit_status("核对订单", "发现待核对记录 #%s" % unresolved.id)
                return self._recover_unresolved(sess, unresolved)
            if self.mode == MODE_SALE:
                prepared = self._prepare_sale(sess)
                if prepared is not None:
                    return prepared
            return self._poll_loop(sess)
        except AuthExpired as exc:
            self._log(logging.ERROR, "登录态失效：%s；任务已停止，请重新扫码登录", redact_text(exc))
            self._emit_status("登录失效", "请重新扫码登录")
            if unresolved is not None:
                self._mark_unknown(unresolved.id, "恢复核对时登录失效")
                self.gate.mark_unknown(self.account)
                return RunOutcome(
                    OUTCOME_UNCERTAIN, run_id=unresolved.id,
                    message="上次订单结果待核对，重新登录后再核对",
                )
            return RunOutcome(OUTCOME_AUTH, message=str(exc))
        except Exception as exc:
            self._log(logging.ERROR, "任务异常退出：%s: %s", exc.__class__.__name__, redact_text(exc))
            self._emit_status("异常", "%s: %s" % (exc.__class__.__name__, redact_text(exc)))
            if unresolved is not None:
                self._mark_unknown(unresolved.id, "恢复核对失败: %s" % exc.__class__.__name__)
                self.gate.mark_unknown(self.account)
                return RunOutcome(
                    OUTCOME_UNCERTAIN, run_id=unresolved.id,
                    message="上次订单结果待核对（恢复核对请求失败）",
                )
            return RunOutcome(OUTCOME_ERROR, message=redact_text(exc))
        finally:
            self.gate.remove_pending_recovery(self._recovery_key)
            if sess is not None:
                try:
                    sess.close()
                except Exception:
                    pass

    # ---------------- 恢复与核对 ----------------

    def _recover_unresolved(self, sess, run: OrderRun) -> RunOutcome:
        if run.baseline_ids is None:
            self._mark_unknown(run.id, "启动前待核对记录缺少未完成订单基线")
            self.gate.mark_unknown(self.account)
            return RunOutcome(
                OUTCOME_UNCERTAIN, run_id=run.id,
                message="上次订单请求缺少基线，需人工在12306核对",
            )
        try:
            current = query_unfinished_ids(sess)
        except AuthExpired as exc:
            self._mark_unknown(run.id, "启动核对时登录态失效: %s" % redact_text(exc))
            self.gate.mark_unknown(self.account)
            return RunOutcome(
                OUTCOME_UNCERTAIN, run_id=run.id,
                message="上次订单结果待核对，重新登录后再核对",
            )
        except TicketError as exc:
            self._mark_unknown(run.id, "启动核对失败: %s" % redact_text(exc))
            self.gate.mark_unknown(self.account)
            return RunOutcome(
                OUTCOME_UNCERTAIN, run_id=run.id,
                message="启动核对请求失败，仍需人工核对",
            )
        new_ids = sorted(current - set(run.baseline_ids))
        if new_ids:
            self._record_ordered(run.id, new_ids, "启动恢复时从未完成订单核对到新订单")
            self._log(logging.WARNING, "上次待核对记录 #%s 已核对到订单：%s", run.id, ", ".join(new_ids))
            self._notify_order_success(new_ids, reconciled=True)
            return RunOutcome(
                OUTCOME_ORDERED, order_ids=tuple(new_ids), run_id=run.id,
                reconciled=True, message="启动核对到已存在订单",
            )
        self._mark_unknown(run.id, "启动核对未发现新增未完成订单，但仍需人工确认")
        self.gate.mark_unknown(self.account)
        self._log(
            logging.WARNING,
            "待核对记录 #%s 未发现新的未完成订单；为避免丢单或重复下单，本任务保持阻断，需人工核对后解除",
            run.id,
        )
        return RunOutcome(
            OUTCOME_UNCERTAIN, run_id=run.id,
            message="上次订单结果仍不明确，须人工核对后解除阻断",
        )

    def _mark_unknown(self, run_id: int, reason: str) -> None:
        try:
            self.journal.update(run_id, PHASE_UNKNOWN, error=redact_text(reason))
        except Exception as exc:
            self._log(logging.ERROR, "写入待核对状态失败：%s", redact_text(exc))

    # ---------------- 轮询 ----------------

    def _poll_loop(self, sess) -> RunOutcome:
        try:
            query_url = discover_query_path(sess)
        except AuthExpired as exc:
            self._log(logging.ERROR, "登录态失效：%s；任务已停止", redact_text(exc))
            return RunOutcome(OUTCOME_AUTH, message=str(exc))
        except TicketError as exc:
            self._log(logging.WARNING, "初始化查询地址失败：%s；将在轮询中重试", redact_text(exc))
            query_url = None

        attempt = 0
        failures = 0
        rate_limit_streak = 0
        max_retry = max(1, int(self.target.max_retry))
        passenger_count = max(1, len(self.target.passengers)) if self.mode != MODE_WATCH else 1
        last_hit_key = None
        last_hit_notice = 0.0
        route_options = self.target.route_options()
        if len(route_options) > 1:
            self._log(
                logging.INFO,
                "站点白名单：请求 %s→%s，按顺序尝试 %s",
                self.target.from_station, self.target.to_station,
                "、".join(option.label for option in route_options),
            )

        while not self.stop_event.is_set() and attempt < max_retry:
            attempt += 1
            delay = None
            if self.gate.enabled and self.gate.status in ("won", "unknown"):
                break
            self._emit_status("查询中", "第 %d 次轮询" % attempt)
            try:
                hit = None
                seat = None
                matched_route = None
                allowed_routes = {
                    (option.from_code.upper(), option.to_code.upper()): option
                    for option in route_options
                }
                collected = {}
                seen_rows = set()
                ignored_count = 0
                for route in route_options:
                    if not query_url:
                        query_url = discover_query_path(sess)
                    tickets, c_url = query(
                        sess, self.target.train_date, route.from_code, route.to_code, query_url
                    )
                    if c_url:
                        candidate = resolve_query_url(c_url)
                        if candidate and candidate != query_url:
                            self._log(logging.INFO, "查询端点已更新")
                            query_url = candidate
                    for ticket in tickets:
                        actual_codes = (
                            str(ticket.get("from_code") or "").strip().upper(),
                            str(ticket.get("to_code") or "").strip().upper(),
                        )
                        identity = ticket_row_key(ticket)
                        first_seen = identity not in seen_rows
                        seen_rows.add(identity)
                        if actual_codes not in allowed_routes:
                            if first_seen:
                                ignored_count += 1
                            continue
                        prefer_this_row = (
                            route.from_code.upper() == actual_codes[0]
                            and route.to_code.upper() == actual_codes[1]
                        )
                        existing = collected.get(identity)
                        if existing is None or (prefer_this_row and not existing[1]):
                            collected[identity] = (ticket, prefer_this_row)
                allowed_tickets = [ticket for ticket, _preferred in collected.values()]
                page_count = len(allowed_tickets)
                candidate_hit, candidate_seat = pick(
                    allowed_tickets, self.target.trains, self.target.seats,
                    passenger_count=passenger_count,
                    exclude_trains=self.target.exclude_trains,
                    train_types=self.target.train_types,
                    depart_from=self.target.depart_from,
                    depart_to=self.target.depart_to,
                    arrive_from=self.target.arrive_from,
                    arrive_to=self.target.arrive_to,
                    sort_by=self.target.sort_by,
                )
                if candidate_hit:
                    hit, seat = candidate_hit, candidate_seat
                    actual_codes = (
                        str(hit.get("from_code") or "").strip().upper(),
                        str(hit.get("to_code") or "").strip().upper(),
                    )
                    matched_route = allowed_routes[actual_codes]
                failures = 0
                rate_limit_streak = 0
                if not hit:
                    scope_text = (
                        "白名单允许站点共 %d 趟车" % page_count
                        if len(route_options) > 1 else "本页 %d 趟车" % page_count
                    )
                    if (
                        self.mode == MODE_SALE and self._sale_epoch is not None
                        and self.clock.now() < self._sale_epoch
                    ):
                        self._emit_status("开售待命", "开售前查票中，第 %d 次轮询" % max(1, attempt))
                    else:
                        self._emit_status(
                            "监控中", "第 %d 次轮询未命中（%s）" % (attempt, scope_text)
                        )
                    if attempt == 1 or attempt % 10 == 0:
                        self._log(
                            logging.INFO, "轮询 #%d 未命中（%s；白名单外 %d 趟已忽略）",
                            attempt, scope_text, ignored_count,
                        )
                    # 开售前待命查询只用于覆盖临界时刻，不消耗 max_retry 次数。
                    if (
                        self.mode == MODE_SALE and self._sale_epoch is not None
                        and self.clock.now() < self._sale_epoch
                    ):
                        attempt = max(0, attempt - 1)
                    delay = self._poll_delay()
                else:
                    count = int(hit.get("seats", {}).get(seat, 0) or 0)
                    count_text = "有" if count >= 999 else count
                    route_label = (
                        matched_route.label if matched_route is not None
                        else "%s→%s" % (self.target.from_station, self.target.to_station)
                    )
                    route_changed = bool(
                        matched_route is not None and (
                            matched_route.from_code != self.target.from_code
                            or matched_route.to_code != self.target.to_code
                        )
                    )
                    hit_detail = "%s %s %s，余票%s" % (
                        hit.get("train_code"), hit.get("start_time"), seat, count_text,
                    )
                    if route_changed:
                        hit_detail = "实际 %s · %s" % (route_label, hit_detail)
                    self._emit_status(
                        "命中余票", hit_detail,
                    )
                    signature = (hit.get("train_code"), hit.get("start_time"), seat, route_label)
                    now = time.monotonic()
                    if signature != last_hit_key or now - last_hit_notice >= self.policy.hit_notice_interval:
                        self._log(
                            logging.INFO, "命中 %s（%s）开车 %s %s 余票 %s",
                            hit.get("train_code"), route_label, hit.get("start_time"), seat, count_text,
                        )
                        self.notifier.send(
                            "12306 有余票",
                            "%s%s %s\n%s 开车 %s %s 余票 %s"
                            % (
                                route_label, "（备选站点）" if route_changed else "",
                                self.target.train_date, hit.get("train_code"),
                                hit.get("start_time"), seat, count_text,
                            ),
                        )
                        last_hit_key = signature
                        last_hit_notice = now
                    if self.mode == MODE_WATCH:
                        delay = self._poll_delay()
                    else:
                        status = self.gate.status if self.gate.enabled else "disabled"
                        if status in ("won", "unknown"):
                            break
                        if status == "committing" or self.gate.pending_recovery_count() > 0:
                            self._log(logging.INFO, "另一账号正在确认或核对订单，本账号暂不提交")
                            delay = self._poll_delay()
                        else:
                            outcome = self._execute_order(sess, hit, seat, route=matched_route)
                            if outcome.kind == OUTCOME_RETRYABLE:
                                delay = self._poll_delay()
                            elif outcome.kind == OUTCOME_ORDERED:
                                if self.gate.enabled:
                                    self.stop_event.set()
                                return outcome
                            elif outcome.kind == OUTCOME_VALIDATED:
                                if self.gate.enabled:
                                    self.stop_event.set()
                                return outcome
                            elif outcome.kind == OUTCOME_STOPPED:
                                return outcome
                            elif outcome.kind == OUTCOME_AUTH:
                                return outcome
                            else:
                                if self.gate.enabled:
                                    self.stop_event.set()
                                return outcome
            except AuthExpired as exc:
                self._log(logging.ERROR, "登录态失效：%s；任务已停止，请重新登录", redact_text(exc))
                return RunOutcome(OUTCOME_AUTH, message=str(exc))
            except EndpointUnavailable as exc:
                failures += 1
                query_url = None
                delay = self._backoff_delay(failures)
                self._log(logging.WARNING, "查询端点失效，将重新发现：%s", redact_text(exc))
            except RateLimited as exc:
                rate_limit_streak += 1
                failures += 1
                if rate_limit_streak >= 3:
                    query_url = None
                retry_after = max(0.0, float(exc.retry_after or 0.0))
                delay = max(retry_after, self._backoff_delay(failures))
                self._log(
                    logging.WARNING, "请求被限流/无数据：%s；退避 %.1f 秒",
                    redact_text(exc), delay,
                )
            except (TransientNetworkError, ProtocolChanged) as exc:
                failures += 1
                if isinstance(exc, ProtocolChanged):
                    query_url = None
                delay = self._backoff_delay(failures)
                self._log(logging.WARNING, "查询暂时失败：%s；退避 %.1f 秒", redact_text(exc), delay)
            except BusinessRejected as exc:
                failures += 1
                delay = self._backoff_delay(failures)
                self._log(logging.WARNING, "查询业务失败：%s", redact_text(exc))
            except TicketError as exc:
                failures += 1
                delay = self._backoff_delay(failures)
                self._log(logging.WARNING, "本轮查询失败：%s", redact_text(exc))

            if attempt >= max_retry:
                break
            if delay is None:
                delay = self._poll_delay()
            if self.stop_event.wait(max(0.1, delay)):
                break

        if self.gate.enabled and self.gate.status in ("won", "unknown"):
            return RunOutcome(OUTCOME_STOPPED, message="其他账号已成功或进入待核对状态")
        if self.stop_event.is_set():
            if getattr(self.stop_event, "personal_stopped", False):
                return RunOutcome(OUTCOME_STOPPED, message="已手动停止该账号")
            if self.gate.enabled and self.gate.status == "won":
                return RunOutcome(OUTCOME_STOPPED, message="其他账号已成功")
            return RunOutcome(OUTCOME_STOPPED, message="已停止")
        return RunOutcome(OUTCOME_EXHAUSTED, message="达到最大轮询次数")

    def _normal_delay(self) -> float:
        low = 1.0 - self.policy.jitter / 2.0
        high = 1.0 + self.policy.jitter / 2.0
        return self.policy.poll_interval * random.uniform(low, high)

    # ---------------- 开售模式 ----------------

    def _prepare_sale(self, sess) -> Optional[RunOutcome]:
        try:
            sale_epoch = sale_start_epoch(self.target)
        except ValueError as exc:
            self._log(logging.ERROR, "开售模式配置无效：%s", redact_text(exc))
            return RunOutcome(OUTCOME_ERROR, message=str(exc))
        self._sale_epoch = sale_epoch
        lead = max(0.0, float(self.policy.sale_lead_seconds))
        window = max(0.0, float(self.policy.sale_window_seconds))
        sale_text = format_china_time(sale_epoch)
        now = self.clock.now()
        self._emit_status("开售待命", "等待 %s 开售" % sale_text)
        # 在开售前提前几秒校准服务器时间，避免较早启动后等待数小时产生时钟漂移。
        sync_gate = sale_epoch - lead - 5.0
        if now < sync_gate:
            self._log(
                logging.INFO,
                "开售模式待命：%s 开售，将在开售前 %.0f 秒校准时间并进入待命",
                sale_text, lead,
            )
            if self._wait_until(sync_gate, "距进入开售待命"):
                return RunOutcome(OUTCOME_STOPPED, message="开售待命期间已停止")
            now = self.clock.now()
        if not self.clock.synced:
            try:
                offset = self.clock.sync(sess)
                self._log(
                    logging.INFO,
                    "服务器时钟已校准：本机偏差 %+.2f 秒，往返 %.2f 秒",
                    offset, self.clock.roundtrip,
                )
            except Exception as exc:
                self._log(
                    logging.WARNING,
                    "服务器时钟校准失败，将使用本机时间：%s", redact_text(exc),
                )
        wake_at = sale_epoch - lead
        now = self.clock.now()
        if now < wake_at:
            self._log(
                logging.INFO,
                "进入开售待命：距 %s 开售还有 %.1f 秒；将在开售前 %.0f 秒开始查票",
                sale_text, sale_epoch - now, lead,
            )
            if self._wait_until(wake_at, "距开售待命"):
                return RunOutcome(OUTCOME_STOPPED, message="开售待命期间已停止")
        now = self.clock.now()
        if now >= sale_epoch + window:
            self._log(logging.INFO, "开售时间 %s 已过且冲刺窗口已结束，切换常规监控捡漏", sale_text)
            self._sale_end_logged = True
            self._emit_status("监控中", "开售窗口已结束，继续捡漏")
        elif now >= sale_epoch:
            self._log(
                logging.INFO,
                "当前已在开售冲刺窗口内（%s 开售）：按 %.1f 秒间隔查票，持续 %.0f 秒",
                sale_text, self.policy.sale_interval, window,
            )
            self._sale_start_logged = True
            self._emit_status("开售冲刺", "正在按开售节奏查票")
        else:
            self._log(logging.INFO, "开售待命中：距 %s 开售 %.1f 秒", sale_text, sale_epoch - now)
            self._emit_status("开售待命", "距 %s 开售约 %.0f 秒" % (sale_text, max(0.0, sale_epoch - now)))
        return None

    def _wait_until(self, target_epoch: float, label: str) -> bool:
        """可被停止事件立即打断的等待；返回 True 表示收到停止请求。"""
        now = self.clock.now()
        remaining = target_epoch - now
        next_notice = time.monotonic() + (60.0 if remaining <= 600 else 300.0)
        while True:
            if self.stop_event.is_set():
                return True
            remaining = target_epoch - self.clock.now()
            if remaining <= 0:
                return self.stop_event.is_set()
            chunk = min(remaining, 30.0 if remaining <= 600 else 300.0)
            if self.stop_event.wait(max(0.01, chunk)):
                return True
            if target_epoch - self.clock.now() <= 0:
                return False
            if time.monotonic() >= next_notice:
                left = target_epoch - self.clock.now()
                self._log(logging.INFO, "%s：还有 %s", label, self._format_duration(left))
                next_notice = time.monotonic() + (60.0 if left <= 600 else 300.0)

    @staticmethod
    def _format_duration(seconds: float) -> str:
        total = int(max(0, seconds))
        hours, rem = divmod(total, 3600)
        minutes, secs = divmod(rem, 60)
        if hours:
            return "%d小时%02d分%02d秒" % (hours, minutes, secs)
        if minutes:
            return "%d分%02d秒" % (minutes, secs)
        return "%d秒" % secs

    def _poll_delay(self) -> float:
        base = self._normal_delay()
        if self.mode != MODE_SALE or self._sale_epoch is None:
            return base
        now = self.clock.now()
        sale_epoch = self._sale_epoch
        end_epoch = sale_epoch + self.policy.sale_window_seconds
        if now < sale_epoch:
            # 开售前待命阶段：把最后一次查询精确对齐到开售时刻，不在临界点盲等一个整周期。
            if now + base > sale_epoch:
                return max(0.05, sale_epoch - now)
            return base
        if now < end_epoch:
            if not self._sale_start_logged:
                self._sale_start_logged = True
                self._log(
                    logging.INFO,
                    "开售时间到！进入 %.0f 秒冲刺窗口，按 %.1f 秒间隔查票；遇限流仍会自动退避",
                    self.policy.sale_window_seconds, self.policy.sale_interval,
                )
            return max(3.0, self.policy.sale_interval * random.uniform(0.95, 1.05))
        if not self._sale_end_logged:
            self._sale_end_logged = True
            self._log(
                logging.INFO,
                "开售冲刺窗口结束，切换常规监控继续捡漏（间隔 %.1f 秒）",
                self.policy.poll_interval,
            )
        return base

    def _backoff_delay(self, failures: int) -> float:
        base = self.policy.poll_interval * (2 ** min(max(0, failures - 1), 6))
        return min(self.policy.max_backoff, max(self.policy.poll_interval, base))

    # ---------------- 下单状态机 ----------------

    def _execute_order(
        self, sess, hit: dict, seat: str, route: Optional[RouteOption] = None
    ) -> RunOutcome:
        effective_route = route or RouteOption(
            self.target.from_station, self.target.to_station,
            self.target.from_code, self.target.to_code,
        )
        route_changed = (
            effective_route.from_code != self.target.from_code
            or effective_route.to_code != self.target.to_code
        )
        run_id = self.journal.create_run(
            self.account, self.target.scope_key, self.mode,
            train_code=str(hit.get("train_code") or ""), seat=seat,
        )
        deadline = time.monotonic() + self.policy.order_deadline
        baseline: Optional[set[str]] = None
        self._emit_status("准备订单", "获取未完成订单基线")
        if route_changed:
            self._log(
                logging.WARNING,
                "使用受控站点替换：请求 %s→%s，实际按 %s→%s 下单（车次 %s）",
                self.target.from_station, self.target.to_station,
                effective_route.from_station, effective_route.to_station,
                hit.get("train_code") or "",
            )

        # 基线要在任何可能产生订单的请求之前获取；获取失败时记录为“基线未知”，
        # 一旦发生不确定结果就只做人工核对，不自动推断订单存在或不存在。
        try:
            baseline = query_unfinished_ids(sess)
            self.journal.update(
                run_id, PHASE_PREPARING,
                baseline_ids=sorted(baseline), set_baseline=True,
            )
        except AuthExpired as exc:
            self._finish_retryable(run_id, "获取未完成订单基线时登录失效: %s" % redact_text(exc))
            self._log(logging.ERROR, "登录态失效：%s；任务已停止", redact_text(exc))
            return RunOutcome(OUTCOME_AUTH, run_id=run_id, message=str(exc))
        except TicketError as exc:
            baseline = None
            self.journal.update(run_id, PHASE_PREPARING, error="未获取到基线: %s" % redact_text(exc))
            self._log(logging.WARNING, "未能获取未完成订单基线；若后续结果不明确将要求人工核对")

        try:
            self._ensure_deadline(deadline, "提交订单前")
            self._emit_status("准备订单", "提交订单请求")
            self._log(logging.INFO, "submitOrderRequest")
            submit_request(sess, hit, self.target.train_date,
                           effective_route.from_station, effective_route.to_station,
                           waitlist=False)
            self.journal.update(run_id, PHASE_SUBMITTED)

            self._ensure_deadline(deadline, "初始化订单前")
            self._log(logging.INFO, "initDc")
            extra = init_dc(sess)
            self.journal.update(run_id, PHASE_TOKEN_READY)

            self._ensure_deadline(deadline, "读取乘车人前")
            self._log(logging.INFO, "getPassengerDTOs / 乘车人全量校验")
            pool = list_passengers(sess, extra["token"])
            chosen = match_passengers(
                pool, self.target.passengers,
                ticket_type=self.target.ticket_type,
                passenger_ticket_types=dict(self.target.passenger_ticket_types),
            )
            self._log(logging.INFO, "乘车人匹配成功：%d/%d", len(chosen), len(self.target.passengers))
            tstr, ostr = build_passenger_strings(chosen, SEAT_CODE[seat])

            self._ensure_deadline(deadline, "订单校验前")
            self._log(logging.INFO, "checkOrderInfo")
            self._emit_status("校验订单", "订单信息与排队人数校验")
            checked = check_order(sess, extra["token"], tstr, ostr)
            extra["isCheckOrderInfo"] = (checked or {}).get("isCheckOrderInfo") or "N"
            self.journal.update(run_id, PHASE_CHECKED)

            self._ensure_deadline(deadline, "查询排队人数前")
            self._log(logging.INFO, "getQueueCount")
            queue_data = queue_count(sess, extra, hit, SEAT_CODE[seat], self.target.train_date)
            self._log(
                logging.INFO, "排队信息：%s",
                redact_text(queue_data.get("countT") or queue_data.get("ticketCount") or "已返回"),
            )
            self.journal.update(run_id, PHASE_QUEUED)

            if self.mode == MODE_VALIDATE:
                self.journal.update(run_id, PHASE_VALIDATED, error="验证模式，未确认占座")
                self._log(logging.INFO, "验证通过：已到达确认占座前，本次未锁定席位")
                return RunOutcome(OUTCOME_VALIDATED, run_id=run_id, message="验证通过，未确认占座")

            if self.stop_event.is_set():
                self._finish_retryable(run_id, "用户停止，未发送确认占座")
                return RunOutcome(OUTCOME_STOPPED, run_id=run_id, message="用户停止，未锁定席位")
            self._ensure_deadline(deadline, "确认占座前")
        except AuthExpired as exc:
            self._finish_retryable(run_id, "登录态失效: %s" % redact_text(exc))
            self._log(logging.ERROR, "登录态失效：%s；任务已停止", redact_text(exc))
            return RunOutcome(OUTCOME_AUTH, run_id=run_id, message=str(exc))
        except (TicketError, OrderDeadlineExceeded) as exc:
            self._finish_retryable(run_id, str(exc))
            self._log(logging.WARNING, "下单未成立，可继续下一轮：%s", redact_text(exc))
            return RunOutcome(OUTCOME_RETRYABLE, run_id=run_id, message=str(exc))
        except Exception as exc:
            self._finish_retryable(run_id, "确认前异常: %s" % exc.__class__.__name__)
            self._log(logging.ERROR, "确认前出现未预期异常：%s", redact_text(exc.__class__.__name__))
            return RunOutcome(OUTCOME_ERROR, run_id=run_id, message="确认前未预期异常")

        if not self.gate.acquire(self.account):
            status = self.gate.status
            self._finish_retryable(run_id, "未取得提交闸门（%s）" % status)
            self._log(logging.INFO, "未取得提交闸门：另一账号正在确认或已有待核对订单")
            kind = OUTCOME_STOPPED if status in ("won", "unknown") else OUTCOME_RETRYABLE
            return RunOutcome(kind, run_id=run_id, message="提交闸门未放行")

        critical_held = True
        self.critical.enter()
        self._emit_status("确认占座", "已取得提交闸门，发送确认请求")
        try:
            # 先落库“确认请求已发出”，再真正发送 confirm；进程在任意时刻崩溃
            # 都会留下 WAIT/CONFIRM 未决记录供下次启动核对。
            try:
                self.journal.update(
                    run_id, PHASE_CONFIRM_SENT,
                    baseline_ids=sorted(baseline) if baseline is not None else None,
                    set_baseline=True,
                )
            except Exception as exc:
                self.gate.release(self.account)
                self._log(logging.ERROR, "确认占座前状态落库失败，未发送请求：%s", redact_text(exc))
                return RunOutcome(OUTCOME_ERROR, run_id=run_id, message="状态落库失败")
            self._log(logging.INFO, "confirmSingleForQueue")
            try:
                confirm(sess, extra["token"], tstr, ostr, extra)
            except BusinessRejected as exc:
                self._finish_retryable(run_id, "服务端明确未成立: %s" % redact_text(exc))
                self.gate.release(self.account)
                self._log(logging.INFO, "确认占座未成立，可继续下一轮：%s", redact_text(exc))
                return RunOutcome(OUTCOME_RETRYABLE, run_id=run_id, message=str(exc))
            except Exception as exc:
                # 请求可能已被服务端处理，也可能未处理；统一进入待核对。
                self.gate.mark_unknown(self.account)
                self._mark_unknown(run_id, "确认占座响应不明确: %s" % redact_text(exc))
                self._log(
                    logging.ERROR, "确认占座结果不明确（%s），停止自动重试并核对未完成订单",
                    redact_text(exc.__class__.__name__),
                )
                return self._reconcile_inline(
                    sess, run_id, baseline, str(exc), route=effective_route
                )

            try:
                self.journal.update(run_id, PHASE_WAIT_ORDER)
            except Exception as exc:
                self._log(logging.WARNING, "写入等待分配状态失败：%s", redact_text(exc))
            self._log(logging.INFO, "占座请求已受理，等待分配席位")
            self._emit_status("排队中", "等待系统分配席位")
            try:
                oid = wait_order(sess, extra["token"], timeout=self.policy.order_wait_timeout)
            except QueueEndedWithoutOrder as exc:
                self._finish_retryable(run_id, "排队结束且未生成订单: %s" % redact_text(exc))
                self.gate.release(self.account)
                self._log(logging.WARNING, "排队结束但未生成订单，可继续下一轮：%s", redact_text(exc))
                return RunOutcome(OUTCOME_RETRYABLE, run_id=run_id, message=str(exc))
            except OrderUncertain as exc:
                self.gate.mark_unknown(self.account)
                self._mark_unknown(run_id, "等待分配超时: %s" % redact_text(exc))
                self._log(logging.WARNING, "等待分配超时，查询未完成订单核对结果")
                return self._reconcile_inline(
                    sess, run_id, baseline, str(exc), route=effective_route
                )
            except Exception as exc:
                self.gate.mark_unknown(self.account)
                self._mark_unknown(run_id, "等待分配时异常: %s" % redact_text(exc))
                self._log(
                    logging.ERROR, "确认后状态查询异常（%s），转入人工核对流程",
                    redact_text(exc.__class__.__name__),
                )
                return self._reconcile_inline(
                    sess, run_id, baseline, str(exc), route=effective_route
                )

            ids = (str(oid),)
            self._record_ordered(run_id, list(ids), "")
            self._log(
                logging.INFO, "下单成功，订单号 %s；实际到发站 %s→%s；请在30分钟内完成支付",
                ids[0], effective_route.from_station, effective_route.to_station,
            )
            self._emit_status(
                "已下单",
                "订单号 %s；实际 %s→%s；请 30 分钟内支付"
                % (ids[0], effective_route.from_station, effective_route.to_station),
            )
            self._notify_order_success(list(ids), reconciled=False, route=effective_route)
            return RunOutcome(OUTCOME_ORDERED, order_ids=ids, run_id=run_id)
        finally:
            if critical_held:
                self.critical.exit()

    def _ensure_deadline(self, deadline: float, stage: str) -> None:
        if time.monotonic() > deadline:
            raise OrderDeadlineExceeded("下单链路超过时间预算（%s）" % stage)

    def _finish_retryable(self, run_id: int, reason: str) -> None:
        try:
            self.journal.update(
                run_id, PHASE_RETRYABLE_FAILED, error=redact_text(reason)
            )
        except Exception as exc:
            self._log(logging.ERROR, "写入失败状态失败：%s", redact_text(exc))

    def _reconcile_inline(
        self, sess, run_id: int, baseline: Optional[set[str]],
        reason: str, route: Optional[RouteOption] = None,
    ) -> RunOutcome:
        self._emit_status("核对订单", "查询未完成订单，确认是否已生成订单")
        if baseline is None:
            self._log(
                logging.ERROR,
                "记录 #%s 缺少基线，待人工核对；本次不会再次提交", run_id,
            )
            return RunOutcome(
                OUTCOME_UNCERTAIN, run_id=run_id,
                message="下单结果待核对（缺少未完成订单基线）",
            )
        try:
            current = query_unfinished_ids(sess)
        except TicketError as exc:
            self._log(
                logging.ERROR,
                "记录 #%s 自动核对失败：%s；保持待核对状态，本次不会再次提交",
                run_id, redact_text(exc),
            )
            return RunOutcome(
                OUTCOME_UNCERTAIN, run_id=run_id,
                message="下单结果待核对（自动核对请求失败）",
            )
        new_ids = sorted(current - set(baseline))
        if new_ids:
            self._record_ordered(run_id, new_ids, "自动核对到新订单")
            self._log(logging.INFO, "未完成订单核对到新订单：%s", ", ".join(new_ids))
            self._notify_order_success(new_ids, reconciled=True, route=route)
            return RunOutcome(
                OUTCOME_ORDERED, order_ids=tuple(new_ids), run_id=run_id,
                reconciled=True, message="从未完成订单核对到订单",
            )
        self._log(
            logging.ERROR,
            "记录 #%s 核对未发现新订单，但仍不足以确认无单；保持阻断，需人工核对后解除",
            run_id,
        )
        return RunOutcome(
            OUTCOME_UNCERTAIN, run_id=run_id,
            message="下单结果仍不明确，请在12306核对后人工解除",
        )

    def _notify_order_success(
        self, order_ids: list[str], *, reconciled: bool,
        route: Optional[RouteOption] = None,
    ) -> None:
        prefix = "核对到已有订单" if reconciled else "已锁定座位"
        effective_route = route or RouteOption(
            self.target.from_station, self.target.to_station,
            self.target.from_code, self.target.to_code,
        )
        route = "%s→%s %s，%s" % (
            effective_route.from_station, effective_route.to_station,
            self.target.train_date, route_train_text(self.target),
        )
        orders_text = ", ".join(order_ids)
        self.notifier.send(
            "12306 %s" % prefix,
            "账号：%s\n行程：%s\n乘车人：%d 位\n订单号：%s\n\n"
            "请在 30 分钟内到 12306 App/网页完成支付。\n不付款请尽快取消订单。"
            % (self.account, route, len(self.target.passengers), orders_text),
        )
        send_after = getattr(self.notifier, "send_after", None)
        if not reconciled and callable(send_after):
            for delay, remaining in (
                (10 * 60, "约 20 分钟"),
                (20 * 60, "约 10 分钟"),
                (25 * 60, "约 5 分钟"),
            ):
                send_after(
                    delay,
                    "12306 付款提醒",
                    "账号：%s\n行程：%s\n订单号：%s\n付款剩余时间：%s。\n"
                    "请尽快到 12306 完成支付，不付款请及时取消订单。"
                    % (self.account, route, orders_text, remaining),
                )

    def _record_ordered(self, run_id: int, order_ids: list[str], reason: str) -> None:
        """订单事实已确认：先更新运行闸门，再尽力落库；落库失败也不退回重试。"""
        self.gate.mark_ordered(self.account)
        try:
            self.journal.update(
                run_id, PHASE_ORDERED, order_id=order_ids[0], order_ids=tuple(order_ids),
                error=reason,
            )
        except Exception as exc:
            self._log(
                logging.ERROR,
                "订单已确认但状态落库失败（%s）；旧未决记录仍可用于重启核对",
                redact_text(exc),
            )


class Competition:
    """一组账号对同一目标竞速；GUI 和 CLI 均可直接使用。"""

    def __init__(
        self,
        jobs,
        policy: RuntimePolicy,
        notifier,
        journal: OrderJournal,
        *,
        stop_on_success: bool = True,
        global_gate: Optional[CommitGate] = None,
        on_result: Optional[Callable[[RunnerJob, RunOutcome], None]] = None,
        on_status: Optional[Callable[[RunnerJob, str, str], None]] = None,
        session_factory: Optional[Callable[[str], RailSession]] = None,
    ):
        self.jobs = list(jobs)
        self.policy = policy
        self.notifier = notifier
        self.journal = journal
        self.stop_on_success = bool(stop_on_success)
        self.on_result = on_result
        self.on_status = on_status
        self.session_factory = session_factory
        self.stop_event = threading.Event()
        self.local_gate = CommitGate(self.stop_on_success)
        self.gate = (
            CompositeCommitGate(self.local_gate, global_gate)
            if global_gate is not None else self.local_gate
        )
        self.critical = CriticalTracker()
        self._threads: list[threading.Thread] = []
        self._job_events = {job.job_id: threading.Event() for job in self.jobs}
        self._results: list[RunOutcome] = []
        self._results_lock = threading.Lock()
        self._started = False
        if self.gate.enabled:
            for job in self.jobs:
                if job.mode in (MODE_BUY, MODE_VALIDATE, MODE_SALE):
                    if self.journal.latest_unresolved_for_account(job.account_name) is not None:
                        self.gate.add_pending_recovery("recovery:" + job.job_id)

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        for index, job in enumerate(self.jobs):
            thread = threading.Thread(
                target=self._run_wrapper, args=(job,),
                name="ticket-worker-%d" % (index + 1), daemon=True,
            )
            self._threads.append(thread)
            thread.start()

    def _run_wrapper(self, job: RunnerJob) -> None:
        outcome = RunOutcome(OUTCOME_ERROR, message="任务未产生结果")
        try:
            stop_control = JobStopControl(
                self.stop_event, self._job_events.get(job.job_id)
            )
            runner = AccountRunner(
                job, self.policy, self.notifier, self.journal, self.gate,
                self.critical, stop_control,
                session_factory=self.session_factory,
                on_status=self._handle_status,
            )
            outcome = runner.run()
        except Exception as exc:
            logger.exception(
                "账号任务异常：%s", redact_text(exc),
                extra={"account": account_prefix(job.account_name)},
            )
            outcome = RunOutcome(OUTCOME_ERROR, message=redact_text(exc))
        finally:
            self._handle_status(job, _outcome_status_text(outcome), outcome.message)
            self._notify_outcome(job, outcome)
            with self._results_lock:
                self._results.append(outcome)
            if self.on_result is not None:
                try:
                    self.on_result(job, outcome)
                except Exception:
                    logger.exception("结果回调异常", extra={"account": account_prefix(job.account_name)})

    def stop(self) -> None:
        self.stop_event.set()

    def stop_job(self, job_id: str) -> bool:
        event = self._job_events.get(job_id)
        if event is None:
            return False
        event.set()
        return True

    def _handle_status(self, job: RunnerJob, state: str, detail: str) -> None:
        if self.on_status is None:
            return
        try:
            self.on_status(job, state, detail)
        except Exception:
            logger.exception("状态回调异常", extra={"account": account_prefix(job.account_name)})

    def _notify_outcome(self, job: RunnerJob, outcome: RunOutcome) -> None:
        send = getattr(self.notifier, "send", None)
        if not callable(send):
            return
        route = "%s→%s %s" % (
            job.target.from_station, job.target.to_station, job.target.train_date
        )
        if outcome.kind == OUTCOME_AUTH:
            title = "12306 登录态失效"
            text = "账号：%s\n行程：%s\n登录态已失效，请重新扫码后再运行。\n详情：%s" % (
                job.account_name, route, redact_text(outcome.message),
            )
        elif outcome.kind == OUTCOME_UNCERTAIN:
            title = "12306 订单待核对"
            text = (
                "账号：%s\n行程：%s\n状态记录：#%s\n订单结果不明确，请先到 12306 核对未完成订单，"
                "再用命令行解除阻断。\n详情：%s"
                % (job.account_name, route, outcome.run_id, redact_text(outcome.message))
            )
        elif outcome.kind == OUTCOME_EXHAUSTED:
            title = "12306 任务结束"
            text = "账号：%s\n行程：%s\n达到最大轮询次数，未完成下单。" % (
                job.account_name, route,
            )
        elif outcome.kind == OUTCOME_ERROR:
            title = "12306 任务异常"
            text = "账号：%s\n行程：%s\n任务异常结束：%s" % (
                job.account_name, route, redact_text(outcome.message),
            )
        else:
            return
        try:
            send(title, text)
        except Exception:
            logger.debug("任务结果通知入队失败", exc_info=True)

    def is_alive(self) -> bool:
        return any(thread.is_alive() for thread in self._threads)

    def in_critical_section(self) -> bool:
        if self.gate.pending_recovery_count() > 0:
            return True
        if self.critical.active() > 0:
            return True
        return self.gate.status in ("committing", "unknown")

    def wait(self, timeout: float | None = None) -> list[RunOutcome]:
        deadline = None if timeout is None else time.monotonic() + timeout
        for thread in self._threads:
            remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
            thread.join(remaining)
        with self._results_lock:
            return list(self._results)

    def results(self) -> list[RunOutcome]:
        with self._results_lock:
            return list(self._results)


def group_jobs_by_target(jobs) -> list[list[RunnerJob]]:
    """按完整行程分组；同一账号在一个调度器里只能出现一次。"""
    groups: dict[object, list[RunnerJob]] = {}
    seen_accounts: set[str] = set()
    for job in jobs:
        if job.account_name in seen_accounts:
            raise ValueError("账号「%s」被重复分配了多个任务；每个账号只能有一个任务" % job.account_name)
        seen_accounts.add(job.account_name)
        groups.setdefault(job.target, []).append(job)
    return list(groups.values())


class TaskCoordinator:
    """多目标调度器：每个行程组独立竞速，组内共享提交闸门，组间互不阻断。"""

    def __init__(
        self,
        jobs,
        policy: RuntimePolicy,
        notifier,
        journal: OrderJournal,
        *,
        stop_on_success: bool = True,
        success_policy: Optional[str] = None,
        max_orders: int = 0,
        on_result: Optional[Callable[[RunnerJob, RunOutcome], None]] = None,
        on_status: Optional[Callable[[RunnerJob, str, str], None]] = None,
        on_complete: Optional[Callable[[list[tuple[RunnerJob, RunOutcome]]], None]] = None,
        session_factory: Optional[Callable[[str], RailSession]] = None,
    ):
        self.jobs = list(jobs)
        if not self.jobs:
            raise ValueError("调度器至少需要一个账号任务")
        self.policy = policy
        if success_policy is None:
            success_policy = SUCCESS_STOP_GROUP if stop_on_success else SUCCESS_STOP_NONE
        if success_policy not in SUCCESS_STOP_POLICIES:
            raise ValueError("未知成功策略: %s" % success_policy)
        if isinstance(max_orders, bool) or not isinstance(max_orders, int) or max_orders < 0:
            raise ValueError("订单上限应为非负整数")
        self.success_policy = success_policy
        self.max_orders = int(max_orders)
        self.stop_on_success = success_policy in (SUCCESS_STOP_GROUP, SUCCESS_STOP_ALL)
        self.on_result = on_result
        self.on_status = on_status
        self.on_complete = on_complete
        self.notifier = notifier
        global_limit = 1 if success_policy == SUCCESS_STOP_ALL else (
            self.max_orders if self.max_orders > 0 else 0
        )
        self.global_gate = (
            CommitGate(True, max_orders=global_limit) if global_limit > 0 else None
        )
        self.job_groups = group_jobs_by_target(self.jobs)
        self._results: list[tuple[RunnerJob, RunOutcome]] = []
        self._results_lock = threading.Lock()
        self._completed = threading.Event()
        self._started = False
        self._competitions = [
            Competition(
                group, policy, notifier, journal,
                stop_on_success=self.stop_on_success,
                global_gate=self.global_gate,
                on_result=self._handle_result,
                on_status=self._handle_status,
                session_factory=session_factory,
            )
            for group in self.job_groups
        ]

    @property
    def target_count(self) -> int:
        return len(self.job_groups)

    def _handle_status(self, job: RunnerJob, state: str, detail: str) -> None:
        if self.on_status is None:
            return
        try:
            self.on_status(job, state, detail)
        except Exception:
            logger.exception("状态回调异常", extra={"account": account_prefix(job.account_name)})

    def _notify_summary(self, pairs: list[tuple[RunnerJob, RunOutcome]]) -> None:
        if len(self.jobs) <= 1:
            return
        send = getattr(self.notifier, "send", None)
        if not callable(send):
            return
        ordered = sum(1 for _, outcome in pairs if outcome.kind == OUTCOME_ORDERED)
        uncertain = sum(1 for _, outcome in pairs if outcome.kind == OUTCOME_UNCERTAIN)
        auth = sum(1 for _, outcome in pairs if outcome.kind == OUTCOME_AUTH)
        lines = []
        for job, outcome in pairs:
            lines.append("%s｜%s→%s %s｜%s" % (
                job.account_name, job.target.from_station, job.target.to_station,
                job.target.train_date, _outcome_status_text(outcome),
            ))
        text = (
            "共 %d 个账号：成功下单 %d，待核对 %d，登录失效 %d，其他 %d。\n\n%s"
            % (len(pairs), ordered, uncertain, auth, len(pairs) - ordered - uncertain - auth,
               "\n".join(lines))
        )
        try:
            send("12306 任务汇总", text)
        except Exception:
            logger.debug("任务汇总通知入队失败", exc_info=True)

    def _handle_result(self, job: RunnerJob, outcome: RunOutcome) -> None:
        with self._results_lock:
            self._results.append((job, outcome))
            complete = len(self._results) >= len(self.jobs)
            pairs = list(self._results) if complete else None
        if self.on_result is not None:
            try:
                self.on_result(job, outcome)
            except Exception:
                logger.exception(
                    "结果回调异常",
                    extra={"account": account_prefix(job.account_name)},
                )
        if complete:
            if self.on_complete is not None:
                try:
                    self.on_complete(pairs or [])
                except Exception:
                    logger.exception("调度完成回调异常")
            self._notify_summary(pairs or [])
            self._completed.set()

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        for competition in self._competitions:
            competition.start()

    def wait(self, timeout: float | None = None) -> list[RunOutcome]:
        self._completed.wait(timeout)
        return [outcome for _, outcome in self.result_pairs()]

    def result_pairs(self) -> list[tuple[RunnerJob, RunOutcome]]:
        with self._results_lock:
            return list(self._results)

    def results(self) -> list[RunOutcome]:
        return [outcome for _, outcome in self.result_pairs()]

    def stop(self) -> None:
        for competition in self._competitions:
            competition.stop()

    def stop_job(self, job_id: str) -> bool:
        for competition in self._competitions:
            if competition.stop_job(job_id):
                return True
        return False

    def is_alive(self) -> bool:
        return any(competition.is_alive() for competition in self._competitions)

    def in_critical_section(self) -> bool:
        return any(competition.in_critical_section() for competition in self._competitions)
