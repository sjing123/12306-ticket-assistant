# -*- coding: utf-8 -*-
"""候选条件只读查询体检：调用官方查询接口但不提交订单。"""
from __future__ import annotations

from domain import SEAT_CODE
from query import (
    RouteTicketCollector, candidate_and_waitlist_report, discover_query_path, query,
    ticket_row_key,
)
from session import RailSession


class ReadonlyCheckCancelled(Exception):
    """只读查询体检被取消（超时/用户停止）；调用方应静默丢弃，不当作失败。"""


REASON_LABELS = {
    "not_whitelisted": "不在优先车次列表",
    "excluded_trains": "在排除车次列表",
    "train_type": "车次类型不在勾选范围",
    "depart_time": "出发时间不在时间窗",
    "arrive_time": "到达时间不在时间窗",
    "not_bookable": "12306 当前不可预订",
    "missing_secret": "缺少下单凭证",
    "seat_or_inventory": "无票或余票不足",
}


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
                report.get("presale") or [], report,
            ),
            "train_rows": _build_train_rows(
                target, allowed_tickets, found, waitlist_found,
                report.get("presale") or [], report,
            ),
            "suggestions": _build_suggestions(target, report),
            "suggestion_actions": _build_suggestion_actions(target, report),
        }
    finally:
        if sess is not None:
            sess.close()


def _count_text(ticket: dict, seat: str) -> str:
    count = int((ticket.get("seats") or {}).get(seat, 0) or 0)
    return "有票" if count >= 999 else "余%d张" % count


def _build_matrix(target, allowed_tickets, found, waitlist_found, presale_results=(), report=None):
    """站对×席别矩阵：单元格直接带具体车次与余票数，不再是笼统的「可购/无票」。"""
    direct: dict[tuple, list] = {}
    for t, seat in found:
        key = (str(t.get("from_code") or "").upper(), str(t.get("to_code") or "").upper(), seat)
        direct.setdefault(key, []).append(t)
    waitlist: dict[tuple, list] = {}
    for t, seat in waitlist_found:
        key = (str(t.get("from_code") or "").upper(), str(t.get("to_code") or "").upper(), seat)
        waitlist.setdefault(key, []).append(t)
    presale = {}
    for item in presale_results or ():
        key = (str(item.get("from_code") or "").upper(), str(item.get("to_code") or "").upper())
        for seat in item.get("seats") or ():
            presale[(key[0], key[1], str(seat))] = str(item.get("sale_time") or "以12306为准")
    matched_by_route: dict[tuple, set] = {}
    for decision in (report or {}).get("decisions") or []:
        if not isinstance(decision, dict):
            continue
        if str(decision.get("outcome") or "") in ("direct", "waitlist", "presale"):
            pair = (
                str(decision.get("from_code") or "").upper(),
                str(decision.get("to_code") or "").upper(),
            )
            matched_by_route.setdefault(pair, set()).add(repr(decision.get("row_key")))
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
            cell_key = (key[0], key[1], seat)
            if cell_key in direct:
                winners = direct[cell_key]
                first = winners[0]
                extra = " 等%d趟" % len(winners) if len(winners) > 1 else ""
                cells[seat] = "可购 %s %s%s" % (
                    str(first.get("train_code") or ""), _count_text(first, seat), extra,
                )
            elif cell_key in waitlist:
                winners = waitlist[cell_key]
                extra = " 等%d趟" % len(winners) if len(winners) > 1 else ""
                cells[seat] = "候补 %s%s" % (str(winners[0].get("train_code") or ""), extra)
            elif cell_key in presale:
                cell = "未起售 %s" % presale[cell_key]
                cells[seat] = cell
            elif tickets:
                cells[seat] = "无票"
            else:
                cells[seat] = "无匹配车次"
        rows.append({
            "route": option.label,
            "from_code": key[0],
            "to_code": key[1],
            "train_count": len(tickets),
            "matched_count": len(matched_by_route.get(key, set())),
            "seats": cells,
        })
    return rows


def _build_train_rows(target, allowed_tickets, found, waitlist_found, presale_results, report):
    """逐车次明细：每趟车的各席别实际余票/候补/未起售状态 + 最终判定/被排除原因。"""
    seats = list(getattr(target, "seats", ()) or ())
    route_labels = {
        (str(o.from_code).upper(), str(o.to_code).upper()): str(o.label)
        for o in target.route_options()
    }
    direct_by_key: dict[tuple, set] = {}
    for ticket, seat in found:
        direct_by_key.setdefault(ticket_row_key(ticket), set()).add(seat)
    waitlist_by_key: dict[tuple, set] = {}
    for ticket, seat in waitlist_found:
        waitlist_by_key.setdefault(ticket_row_key(ticket), set()).add(seat)
    presale_by_key = {}
    for item in presale_results or ():
        if isinstance(item, dict) and isinstance(item.get("ticket"), dict):
            presale_by_key[ticket_row_key(item["ticket"])] = item
    decision_by_key = {}
    for decision in (report or {}).get("decisions") or []:
        if isinstance(decision, dict) and "row_key" in decision:
            decision_by_key[decision["row_key"]] = decision
    rows = []
    for ticket in allowed_tickets:
        key = ticket_row_key(ticket)
        decision = decision_by_key.get(key) or {}
        outcome = str(decision.get("outcome") or "")
        reason = str(decision.get("reason") or "")
        presale_item = presale_by_key.get(key) or {}
        presale_seats = set(presale_item.get("seats") or ())
        sale_time = str(presale_item.get("sale_time") or "")
        seat_texts = {}
        for seat in seats:
            seat_code = SEAT_CODE.get(seat, "")
            seat_types = str(ticket.get("seat_types") or "")
            if seat_code and seat_types and seat_code not in seat_types:
                seat_texts[seat] = "—"
                continue
            raw = str((ticket.get("seat_status") or {}).get(seat, "") or "").strip()
            count = int((ticket.get("seats") or {}).get(seat, 0) or 0)
            if seat in direct_by_key.get(key, set()):
                seat_texts[seat] = "可购·有票" if count >= 999 else "可购·余%d张" % count
            elif seat in waitlist_by_key.get(key, set()):
                seat_texts[seat] = "候补"
            elif seat in presale_seats:
                seat_texts[seat] = "未起售·%s" % (sale_time or "以12306为准")
            elif raw == "*":
                seat_texts[seat] = "未起售"
            elif raw == "候补":
                seat_texts[seat] = "候补"
            elif count >= 999:
                seat_texts[seat] = "有票"
            elif count > 0:
                seat_texts[seat] = "余%d张" % count
            elif raw in ("", "无", "--", "0"):
                seat_texts[seat] = "无票"
            else:
                seat_texts[seat] = raw
        if outcome == "direct":
            verdict = "可购命中"
        elif outcome == "waitlist":
            verdict = "可候补（需在 12306 手动提交候补）"
        elif outcome == "presale":
            verdict = "未起售%s" % (" " + sale_time if sale_time else "")
        elif outcome == "removed":
            verdict = "被排除：" + REASON_LABELS.get(reason, reason or "条件不符")
            if reason == "not_bookable":
                button = str(ticket.get("button_text") or "").strip()
                if button:
                    verdict += "（%s）" % button
        else:
            verdict = "未命中"
        pair = (str(ticket.get("from_code") or "").upper(), str(ticket.get("to_code") or "").upper())
        rows.append({
            "train_code": str(ticket.get("train_code") or ""),
            "route": route_labels.get(pair, "%s→%s" % (pair[0], pair[1])),
            "start_time": str(ticket.get("start_time") or ""),
            "arrive_time": str(ticket.get("arrive_time") or ""),
            "duration": str(ticket.get("duration") or ""),
            "outcome": outcome,
            "reason": reason,
            "verdict": verdict,
            "seats": seat_texts,
        })
    priority = {"direct": 0, "waitlist": 1, "presale": 2, "removed": 3}
    rows.sort(key=lambda row: (priority.get(row["outcome"], 4), row["start_time"], row["train_code"]))
    return rows


def _build_suggestions(target, report) -> list[str]:
    """根据被条件排除的统计与示例，给出可操作的调整建议（只读体检本身不下单）。"""
    removed = (report or {}).get("removed") or {}
    examples = (report or {}).get("examples") or {}
    required = max(1, len(target.passengers))
    suggestions: list[str] = []

    def count_of(key: str) -> int:
        try:
            return int(removed.get(key) or 0)
        except (TypeError, ValueError):
            return 0

    def example_pairs(key: str, field: str) -> list[str]:
        pairs = []
        for item in examples.get(key) or ():
            if not isinstance(item, dict):
                continue
            code = str(item.get("train_code") or "")
            value = str(item.get(field) or "")
            if code and value:
                pairs.append("%s %s" % (code, value))
            elif code:
                pairs.append(code)
        return pairs[:3]

    if count_of("not_whitelisted"):
        train_text = "、".join(getattr(target, "trains", ()) or ()) or "未填"
        suggestions.append(
            "「优先车次」限制排除了 %d 趟（当前列表：%s）；想纳入更多车次可清空或补充车次列表。"
            % (count_of("not_whitelisted"), train_text)
        )
    if count_of("excluded_trains"):
        suggestions.append("有 %d 趟在「排除车次」列表里，确认没有误排除。" % count_of("excluded_trains"))
    if count_of("train_type"):
        detail = example_pairs("train_type", "train_type")
        suggestions.append(
            "车次类型不在勾选范围排除了 %d 趟%s；可勾选对应类型。"
            % (count_of("train_type"), ("（如 " + "、".join(detail) + "）") if detail else "")
        )
    if count_of("depart_time"):
        detail = example_pairs("depart_time", "start_time")
        suggestions.append(
            "出发时间窗 %s–%s 排除了 %d 趟%s；可放宽出发时间范围。"
            % (target.depart_from, target.depart_to, count_of("depart_time"),
               ("（如 " + "、".join(detail) + "）") if detail else "")
        )
    if count_of("arrive_time"):
        detail = example_pairs("arrive_time", "arrive_time")
        suggestions.append(
            "到达时间窗 %s–%s 排除了 %d 趟%s；可放宽到达时间范围。"
            % (target.arrive_from, target.arrive_to, count_of("arrive_time"),
               ("（如 " + "、".join(detail) + "）") if detail else "")
        )
    if count_of("not_bookable"):
        detail = []
        for item in examples.get("not_bookable") or ():
            if not isinstance(item, dict):
                continue
            code = str(item.get("train_code") or "")
            button = str(item.get("button_text") or "").strip()
            if code:
                detail.append("%s %s" % (code, button) if button else code)
        suggestions.append(
            "有 %d 趟 12306 当前不可预订%s；通常是停运/调图/维护，与筛选条件无关。"
            % (count_of("not_bookable"), ("（如 " + "、".join(detail[:3]) + "）") if detail else "")
        )
    if count_of("seat_or_inventory"):
        suggestions.append(
            "有 %d 趟无票或余票不足 %d 位乘车人；可考虑候补、减少乘车人数或放宽席别。"
            % (count_of("seat_or_inventory"), required)
        )
    if count_of("missing_secret"):
        suggestions.append("有 %d 趟缺少下单凭证（12306 返回不完整），可稍后重新体检。" % count_of("missing_secret"))
    return suggestions


def _build_suggestion_actions(target, report) -> list[dict]:
    """把可由界面直接应用的调整项变成结构化动作（供体检窗口「一键应用并重查」按钮）。"""
    removed = (report or {}).get("removed") or {}

    def count_of(key: str) -> int:
        try:
            return int(removed.get(key) or 0)
        except (TypeError, ValueError):
            return 0

    actions: list[dict] = []
    if count_of("not_whitelisted"):
        actions.append({"kind": "clear_trains", "label": "清空优先车次并重新体检"})
    if count_of("train_type"):
        actions.append({"kind": "enable_all_types", "label": "勾选全部车次类型并重新体检"})
    if count_of("depart_time"):
        actions.append({"kind": "clear_depart", "label": "取消出发时间限制并重新体检"})
    if count_of("arrive_time"):
        actions.append({"kind": "clear_arrive", "label": "取消到达时间限制并重新体检"})
    return actions
