# -*- coding: utf-8 -*-
"""CLI：与桌面端共用 engine 的轮询、幂等下单、状态库和异步通知。"""
from __future__ import annotations

import argparse
import logging
import os
import sys
from dataclasses import replace

from credentials import list_accounts
from domain import (
    AccountConfig, MODE_BUY, MODE_OBSERVE, MODE_SALE, MODE_VALIDATE, MODE_WATCH, OUTCOME_AUTH,
    OUTCOME_EXHAUSTED, OUTCOME_ORDERED, OUTCOME_STOPPED, OUTCOME_UNCERTAIN,
    OUTCOME_VALIDATED, RunnerJob,
)
from engine import TaskCoordinator
from errors import ConfigError, TicketError
from logging_utils import configure_logging, redact_text
from notify import AsyncNotifier
from profile_config import IS_PUBLIC
from settings import load_config, resolve_station_codes
from server_clock import sale_start_datetime
from state import OrderJournal
from station import load_stations
from runtime_paths import app_dir

HERE = app_dir()
log = logging.getLogger("ticket12306.main")


def resolve_cli_accounts(config, stored: list[tuple[str, str]], selected=None) -> list[AccountConfig]:
    """配置内联 Cookie 优先；空 Cookie 由同名/唯一本地账号补全。"""
    selected = list(selected or [])
    stored_map = dict(stored)
    resolved: list[AccountConfig] = []
    if config.accounts:
        for account in config.accounts:
            cookie = account.cookie.strip()
            if not cookie:
                cookie = stored_map.get(account.name, "")
            if not cookie and len(config.accounts) == 1:
                cookie = stored_map.get("默认", "")
            if not cookie:
                raise ConfigError("账号「%s」没有 Cookie，请扫码登录或写入本地账号缓存" % account.name)
            resolved.append(AccountConfig(account.name, cookie))
    else:
        resolved = [AccountConfig(name, cookie) for name, cookie in stored]
    if selected:
        wanted = set(selected)
        names = {acc.name for acc in resolved}
        unknown = sorted(wanted - names)
        if unknown:
            raise ConfigError("找不到所选账号: %s" % ", ".join(unknown))
        resolved = [acc for acc in resolved if acc.name in wanted]
    if not resolved:
        raise ConfigError("没有可用账号：先扫码登录，或在配置中提供 accounts")
    return resolved


def build_assignment_jobs(config, accounts, stations, mode: str, selected=None):
    """按 targets[].accounts 生成账号任务；每个账号只对应一个行程。"""
    selected_set = set(selected or [])
    account_map = {account.name: account for account in accounts}
    jobs = []
    assigned_selected: set[str] = set()
    for index, (target, names) in enumerate(zip(config.targets, config.target_accounts)):
        resolved_target = resolve_station_codes(
            target, stations, getattr(config, "station_aliases", None)
        )
        for name in names:
            if selected_set and name not in selected_set:
                continue
            account = account_map.get(name)
            if account is None:
                raise ConfigError(
                    "targets[%d].accounts 引用了未配置或未登录的账号: %s" % (index, name)
                )
            jobs.append(RunnerJob(name, account.cookie, resolved_target, mode))
            if name in selected_set:
                assigned_selected.add(name)
    if not jobs:
        raise ConfigError("没有匹配到可执行的账号任务")
    if selected_set:
        missing = sorted(selected_set - assigned_selected)
        if missing:
            raise ConfigError("所选账号未分配到任何 target: %s" % ", ".join(missing))
    return jobs


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="12306 余票监控与自动下单")
    parser.add_argument("-c", "--config", default=os.path.join(HERE, "config.yaml"))
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--dry-run", action="store_true", help="持续监控并推送，不进入下单链路")
    group.add_argument("--no-confirm", action="store_true",
                       help="首次命中后走到确认占座前停下，用于验证链路")
    group.add_argument("--sale", action="store_true",
                       help="开售模式：按出发站起售时间提前待命，到点冲刺查票并自动下单")
    if not IS_PUBLIC:
        group.add_argument("--observe", action="store_true",
                           help="只读观测（dry-run）：按开售节奏精确校时/边界探测/查票，命中只记录 would_hit，绝不下单")
    parser.add_argument("--account", action="append", default=[],
                        help="只使用指定账号；可重复传入")
    parser.add_argument("--experiment-tag", default="",
                        help="实验标签（可选，最长 60 字符），仅写入本地 run_summary 供报表分组")
    parser.add_argument("--resolve-run", type=int, default=None,
                        help="人工核对后解除指定待核对记录")
    parser.add_argument("--outcome", choices=("no-order", "ordered"), default=None,
                        help="配合 --resolve-run：人工确认无单或已有订单")
    parser.add_argument("--order-id", default="", help="配合 --outcome ordered 指定订单号")
    return parser


def _manual_resolve(journal: OrderJournal, args) -> int:
    if args.outcome is None:
        log.error("--resolve-run 需同时指定 --outcome no-order 或 --outcome ordered")
        return 2
    try:
        run = journal.manual_resolve(
            args.resolve_run, no_order=(args.outcome == "no-order"),
            order_id=args.order_id,
        )
    except TicketError as exc:
        log.error("解除待核对记录失败：%s", redact_text(exc))
        return 2
    log.info("记录 #%s 已人工处理为 %s%s", run.id, run.phase,
             ("，订单号 " + run.order_id) if run.order_id else "")
    return 0


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    configure_logging(os.path.join(HERE, "cache", "logs"), console=True)
    experiment_tag = " ".join(str(args.experiment_tag or "").split())[:60]
    try:
        journal = OrderJournal()
    except Exception as exc:
        log.error("打开订单状态库失败：%s", redact_text(exc))
        return 2

    if args.resolve_run is not None:
        return _manual_resolve(journal, args)

    try:
        config = load_config(args.config)
        accounts = resolve_cli_accounts(config, list_accounts(), args.account)
        stations = load_stations()
        targets = [
            resolve_station_codes(target, stations, config.station_aliases)
            for target in config.targets
        ]
    except (ConfigError, TicketError, RuntimeError, KeyError) as exc:
        log.error("启动前检查失败：%s", redact_text(exc))
        return 2

    mode = (
        MODE_WATCH if args.dry_run
        else (
            MODE_OBSERVE if getattr(args, "observe", False)
            else (MODE_VALIDATE if args.no_confirm else (MODE_SALE if args.sale else MODE_BUY))
        )
    )
    assigned_jobs = None
    if config.has_account_assignments:
        try:
            assigned_jobs = build_assignment_jobs(
                config, accounts, stations, mode, args.account
            )
        except ConfigError as exc:
            log.error("任务分配无效：%s", redact_text(exc))
            return 2
    if assigned_jobs is not None and experiment_tag:
        assigned_jobs = [
            replace(job, experiment_tag=experiment_tag) for job in assigned_jobs
        ]
    if mode in (MODE_SALE, MODE_OBSERVE):
        check_targets = []
        if assigned_jobs is not None:
            for job in assigned_jobs:
                if job.target not in check_targets:
                    check_targets.append(job.target)
        else:
            check_targets = list(targets)
        for index, target in enumerate(check_targets):
            if not target.sale_time:
                log.error("第 %d 个任务行程启用了开售节奏，但未配置 sale_time（出发站起售时间）" % (index + 1))
                return 2
            try:
                sale_dt = sale_start_datetime(target)
            except ValueError as exc:
                log.error("第 %d 个任务行程开售时间配置无效：%s" % (index + 1, redact_text(exc)))
                return 2
            log.info(
                "开售模式：%s 起售，出发站开售时间按 %s",
                sale_dt.strftime("%Y-%m-%d %H:%M:%S"), target.sale_time,
            )
    notifier = AsyncNotifier(config.notify)
    overall = 1
    interrupted = False
    try:
        if assigned_jobs is not None:
            for job in assigned_jobs:
                log.info(
                    "任务分配：账号 %s -> %s→%s %s；优先车次=%s；模式=%s",
                    job.account_name, job.target.from_station, job.target.to_station,
                    job.target.train_date, ",".join(job.target.trains) or "按排序", mode,
                )
            coordinator = TaskCoordinator(
                assigned_jobs, config.runtime, notifier, journal,
                success_policy=config.runtime.success_policy,
                max_orders=config.runtime.max_orders,
            )
            coordinator.start()
            try:
                outcomes = coordinator.wait()
            except KeyboardInterrupt:
                interrupted = True
                log.warning("收到停止信号；确认占座后的等待将继续到订单结果明确")
                coordinator.stop()
                outcomes = coordinator.wait()

            kinds = {outcome.kind for outcome in outcomes}
            for job, outcome in coordinator.result_pairs():
                if outcome.kind == OUTCOME_ORDERED:
                    log.info(
                        "账号 %s 下单成功：%s → %s %s；订单号=%s",
                        job.account_name, job.target.from_station, job.target.to_station,
                        job.target.train_date, ", ".join(outcome.order_ids),
                    )
                elif outcome.kind == OUTCOME_UNCERTAIN:
                    log.error(
                        "账号 %s 订单结果待核对（状态记录 #%s）：%s",
                        job.account_name, outcome.run_id, redact_text(outcome.message),
                    )
                elif outcome.kind == OUTCOME_AUTH:
                    log.error("账号 %s 登录态失效，本任务已停止", job.account_name)
                elif not interrupted and outcome.kind == OUTCOME_EXHAUSTED:
                    log.warning("账号 %s 达到最大轮询次数，未完成下单", job.account_name)
            if OUTCOME_UNCERTAIN in kinds:
                log.error(
                    "请先在 12306 核对未完成订单，再用 "
                    "main.py --resolve-run ID --outcome no-order|ordered 解除阻断"
                )
                overall = 3
            elif OUTCOME_ORDERED in kinds or OUTCOME_VALIDATED in kinds:
                overall = 0
            elif interrupted:
                overall = 130
            elif OUTCOME_AUTH in kinds and all(
                outcome.kind in (OUTCOME_AUTH, OUTCOME_STOPPED) for outcome in outcomes
            ):
                overall = 1
            else:
                overall = 1
        else:
            for target in targets:
                jobs = [
                    RunnerJob(
                        account.name, account.cookie, target, mode,
                        experiment_tag=experiment_tag,
                    )
                    for account in accounts
                ]
                log.info(
                    "开始任务：%s -> %s %s；账号=%s；模式=%s",
                    target.from_station, target.to_station, target.train_date,
                    ", ".join(account.name for account in accounts), mode,
                )
                competition = TaskCoordinator(
                    jobs, config.runtime, notifier, journal,
                    success_policy=config.runtime.success_policy,
                    max_orders=config.runtime.max_orders,
                )
                competition.start()
                try:
                    outcomes = competition.wait()
                except KeyboardInterrupt:
                    interrupted = True
                    log.warning("收到停止信号；确认占座后的等待将继续到订单结果明确")
                    competition.stop()
                    outcomes = competition.wait()

                kinds = {outcome.kind for outcome in outcomes}
                if OUTCOME_UNCERTAIN in kinds:
                    for outcome in outcomes:
                        if outcome.kind == OUTCOME_UNCERTAIN:
                            log.error(
                                "订单结果待核对（状态记录 #%s）：%s",
                                outcome.run_id, redact_text(outcome.message),
                            )
                    log.error(
                        "已停止后续目标。请先在12306核对订单，再用 "
                        "main.py --resolve-run ID --outcome no-order|ordered 解除阻断"
                    )
                    overall = 3
                    break
                if OUTCOME_ORDERED in kinds or OUTCOME_VALIDATED in kinds:
                    overall = 0
                    break
                if OUTCOME_AUTH in kinds and all(
                    outcome.kind in (OUTCOME_AUTH, OUTCOME_STOPPED) for outcome in outcomes
                ):
                    overall = 1
                    log.error("登录态失效，当前目标已停止")
                    break
                if not interrupted and OUTCOME_EXHAUSTED in kinds:
                    log.warning("目标达到最大轮询次数，未完成下单")
                if interrupted:
                    overall = 130
                    break
    finally:
        # 交易已经在状态机内完成；退出前给异步通知一个有界发送窗口。
        notifier.close(wait=True, timeout=5.0)
    return overall


if __name__ == "__main__":
    sys.exit(main())
