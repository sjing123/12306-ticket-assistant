# -*- coding: utf-8 -*-
"""候选条件只读查询体检：调用官方查询接口但不提交订单。"""
from __future__ import annotations

from query import (
    RouteTicketCollector, candidate_and_waitlist_report, discover_query_path, query,
)
from session import RailSession


def run_readonly_check(target, cookie, *, time_mode="exact"):
    """按 target 的站对/席别/时间窗实际查询一次；只读，不进入下单链路。"""
    sess = None
    try:
        sess = RailSession(cookie, background_interval=3.0, transaction_interval=0.5)
        sess.bootstrap()
        query_url = discover_query_path(sess)
        collector = RouteTicketCollector(target.route_options())
        while True:
            pending = collector.pending_routes()
            if not pending:
                break
            route = pending[0]
            tickets, _ = query(
                sess, target.train_date, route.from_code, route.to_code, query_url
            )
            collector.add(route, tickets)
        allowed_tickets = collector.tickets()
        found, waitlist_found, report = candidate_and_waitlist_report(
            allowed_tickets, target.trains, target.seats,
            passenger_count=max(1, len(target.passengers)),
            exclude_trains=target.exclude_trains,
            train_types=target.train_types,
            depart_from=target.depart_from, depart_to=target.depart_to,
            arrive_from=target.arrive_from, arrive_to=target.arrive_to,
            sort_by=target.sort_by,
        )
        return {
            "total": int(report.get("total", len(allowed_tickets)) or 0),
            "unique_rows": len(collector.seen_rows),
            "direct_matches": len(found),
            "waitlist_matches": len(waitlist_found),
            "station_ignored": collector.ignored_count,
            "route_requests": len(collector.queried_routes),
            "route_labels": [option.label for option in target.route_options()],
            "removed": dict(report.get("removed") or {}),
            "examples": report.get("examples") or {},
            "time_mode": time_mode,
        }
    finally:
        if sess is not None:
            sess.close()
