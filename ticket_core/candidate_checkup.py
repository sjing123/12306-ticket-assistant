# -*- coding: utf-8 -*-
"""候选条件只读查询体检：调用官方查询接口但不提交订单。"""
from __future__ import annotations

from query import (
    RouteTicketCollector, candidate_and_waitlist_report, discover_query_path, query,
)
from session import RailSession


class ReadonlyCheckCancelled(Exception):
    """只读查询体检被取消（超时/用户停止）；调用方应静默丢弃，不当作失败。"""


def run_readonly_check(target, cookie, *, time_mode="exact", progress=None, cancel_event=None):
    """按 target 的站对/席别/时间窗实际查询一次；只读，不进入下单链路。"""

    def beat(text):
        if progress is not None:
            try:
                progress(text)
            except Exception:
                pass

    def cancelled():
        return cancel_event is not None and cancel_event.is_set()

    sess = None
    try:
        if cancelled():
            raise ReadonlyCheckCancelled("已取消只读查询体检")
        beat("正在初始化 12306 查询会话 …")
        sess = RailSession(cookie, background_interval=3.0, transaction_interval=0.5)
        sess.bootstrap()
        if cancelled():
            raise ReadonlyCheckCancelled("已取消只读查询体检")
        beat("正在获取余票查询路径 …")
        query_url = discover_query_path(sess)
        if cancelled():
            raise ReadonlyCheckCancelled("已取消只读查询体检")
        route_options = target.route_options()
        collector = RouteTicketCollector(route_options)
        total_routes = len(route_options)
        while True:
            pending = collector.pending_routes()
            if not pending:
                break
            route = pending[0]
            if cancelled():
                raise ReadonlyCheckCancelled("已取消只读查询体检")
            beat("正在查询站对 %d/%d：%s …" % (
                min(total_routes, len(collector.queried_routes) + 1),
                total_routes, route.label,
            ))
            tickets, _ = query(
                sess, target.train_date, route.from_code, route.to_code, query_url
            )
            collector.add(route, tickets)
            if cancelled():
                raise ReadonlyCheckCancelled("已取消只读查询体检")
        beat("正在整理候选结果 …")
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
            "presale": list(report.get("presale") or []),
            "presale_count": len(report.get("presale") or []),
            "matrix": _build_matrix(
                target, allowed_tickets, found, waitlist_found,
                report.get("presale") or [],
            ),
        }
    finally:
        if sess is not None:
            sess.close()


def _build_matrix(target, allowed_tickets, found, waitlist_found, presale_results=()):
    direct = {
        (str(t.get("from_code") or "").upper(), str(t.get("to_code") or "").upper(), seat)
        for t, seat in found
    }
    waitlist = {
        (str(t.get("from_code") or "").upper(), str(t.get("to_code") or "").upper(), seat)
        for t, seat in waitlist_found
    }
    presale = {}
    for item in presale_results or ():
        key = (str(item.get("from_code") or "").upper(), str(item.get("to_code") or "").upper())
        for seat in item.get("seats") or ():
            presale[(key[0], key[1], str(seat))] = str(item.get("sale_time") or "以12306为准")
    by_route = {}
    for ticket in allowed_tickets:
        key = (str(ticket.get("from_code") or "").upper(), str(ticket.get("to_code") or "").upper())
        by_route.setdefault(key, []).append(ticket)
    rows = []
    for option in target.route_options():
        key = (str(option.from_code).upper(), str(option.to_code).upper())
        tickets = by_route.get(key, [])
        cells = {}
        for seat in target.seats:
            if (key[0], key[1], seat) in direct:
                cells[seat] = "可购"
            elif (key[0], key[1], seat) in waitlist:
                cells[seat] = "候补"
            elif (key[0], key[1], seat) in presale:
                cells[seat] = "未起售 %s" % presale[(key[0], key[1], seat)]
            elif tickets:
                cells[seat] = "无票"
            else:
                cells[seat] = "无匹配车次"
        rows.append({
            "route": option.label,
            "from_code": key[0],
            "to_code": key[1],
            "train_count": len(tickets),
            "seats": cells,
        })
    return rows
