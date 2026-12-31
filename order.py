# -*- coding: utf-8 -*-
"""12306 下单接口封装：只负责协议，不决定是否重试。

交易请求统一使用 priority="transaction"，与后台低频轮询解耦。
确认占座后的异常由 engine 状态机处理为 UNKNOWN，避免重复提交。
"""
from __future__ import annotations

import datetime
import re
import time

from domain import passenger_key
from errors import (
    AuthError, AuthExpired, BusinessRejected, OrderUncertain,
    PassengerMatchError, ProtocolChanged, QueueEndedWithoutOrder, RateLimited,
    TicketError, TransientNetworkError,
)
from session import RailSession, check_http_status, read_json

_WEEKDAY = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
_MONTH = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
          "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

BASE = "https://kyfw.12306.cn/otn"
SUBMIT_URL = BASE + "/leftTicket/submitOrderRequest"
INIT_DC_URL = BASE + "/confirmPassenger/initDc"
PASSENGERS_URL = BASE + "/confirmPassenger/getPassengerDTOs"
CHECK_URL = BASE + "/confirmPassenger/checkOrderInfo"
QUEUE_URL = BASE + "/confirmPassenger/getQueueCount"
CONFIRM_URL = BASE + "/confirmPassenger/confirmSingleForQueue"
WAIT_URL = BASE + "/confirmPassenger/queryOrderWaitTime"
RESULT_URL = BASE + "/confirmPassenger/resultOrderForDcQueue"
ORDER_CACHE_URL = BASE + "/queryOrder/queryMyOrderNoComplete"

ORDER_STEPS = {"submit", "init", "passengers", "check", "queue", "confirm", "wait"}


class OrderError(TicketError):
    """兼容旧调用方的别名：下单链路的业务性失败。"""


def js_date(train_date: str) -> str:
    """对齐 12306 前端 new Date(...).toString() 的格式。"""
    d = datetime.datetime.strptime(train_date, "%Y-%m-%d")
    return "%s %s %02d %d 00:00:00 GMT+0800 (China Standard Time)" % (
        _WEEKDAY[d.weekday()], _MONTH[d.month - 1], d.day, d.year)


def _is_login_html(resp) -> bool:
    url = (getattr(resp, "url", "") or "").lower()
    if any(marker in url for marker in ("/login", "passport", "login.html", "initlogin")):
        return True
    try:
        text = (resp.text or "").lower()
    except Exception:
        return False
    return any(marker in text for marker in ("type=\"password\"", "登录页", "用户登录", "请登录"))


def submit_request(sess: RailSession, ticket: dict, train_date: str,
                   from_name: str, to_name: str, waitlist: bool = False):
    data = {
        "secretStr": ticket["secret_str"],
        "train_date": train_date,
        "back_train_date": time.strftime("%Y-%m-%d"),
        "tour_flag": "fc" if waitlist else "dc",
        "purpose_codes": "ADULT",
        "query_from_station_name": from_name,
        "query_to_station_name": to_name,
        "undefined": "",
    }
    resp = sess.post(SUBMIT_URL, data=data, priority="transaction")
    return read_json(resp, "submitOrderRequest")


def _extract_js_field(html: str, key: str) -> str:
    match = re.search(
        r"['\"]%s['\"]\s*:\s*['\"]([^'\"]*)['\"]" % re.escape(key), html
    )
    return match.group(1) if match else ""


def init_dc(sess: RailSession) -> dict:
    resp = sess.post(INIT_DC_URL, data={"_json_att": ""}, priority="transaction")
    check_http_status(resp, "initDc")
    try:
        html = resp.text or ""
    except Exception as exc:
        raise ProtocolChanged("initDc 页面解码失败") from exc

    token_patterns = (
        r"globalRepeatSubmitToken\s*=\s*['\"]([^'\"]+)['\"]",
        r"['\"]globalRepeatSubmitToken['\"]\s*:\s*['\"]([^'\"]+)['\"]",
    )
    token = next((m.group(1) for p in token_patterns if (m := re.search(p, html))), "")
    if not token:
        if _is_login_html(resp):
            raise AuthExpired("initDc 返回登录页，登录态已失效")
        raise ProtocolChanged("initDc 未取到 RepeatSubmitToken（页面结构可能变更）")

    extra = {"token": token}
    for key in ("key_check_isChange", "leftTicketStr", "train_location", "ypInfoDetail"):
        extra[key] = _extract_js_field(html, key)
    missing = [key for key in ("key_check_isChange", "leftTicketStr", "train_location", "ypInfoDetail")
               if not extra[key]]
    if missing:
        raise ProtocolChanged("initDc 缺少关键字段: %s" % ", ".join(missing))
    return extra


def list_passengers(sess: RailSession, token: str) -> list[dict]:
    resp = sess.post(
        PASSENGERS_URL,
        data={"_json_att": "", "REPEAT_SUBMIT_TOKEN": token},
        priority="transaction",
    )
    body = read_json(resp, "getPassengerDTOs")
    data = body.get("data")
    if not isinstance(data, dict):
        raise ProtocolChanged("getPassengerDTOs 缺少 data 对象")
    rows = data.get("normal_passengers")
    if rows is None:
        rows = []
    if not isinstance(rows, list):
        raise ProtocolChanged("getPassengerDTOs 的 normal_passengers 不是列表")
    return [row for row in rows if isinstance(row, dict) and row.get("passenger_name")]


def match_passengers(pool: list[dict], requested, *, ticket_type=None,
                     passenger_ticket_types: dict | None = None) -> list[dict]:
    """全量匹配，禁止只购买请求列表的子集。

    匹配顺序：稳定键 > 姓名。姓名对应多人时视为歧义并终止。
    """
    requested = list(requested or [])
    if not requested:
        raise PassengerMatchError("本次下单未选择任何乘车人")
    overrides = dict(passenger_ticket_types or {})
    chosen: list[dict] = []
    used: set[str] = set()
    for token in requested:
        token = str(token)
        matches = [p for p in pool if passenger_key(p) == token]
        if not matches:
            matches = [p for p in pool if str(p.get("passenger_name", "")) == token]
        if not matches:
            raise PassengerMatchError("所选乘车人与账号联系人不匹配，缺少 1 项")
        if len(matches) > 1:
            raise PassengerMatchError("账号中存在多个同名乘车人，仅凭姓名不足以唯一匹配")
        passenger = matches[0]
        key = passenger_key(passenger)
        if key in used:
            raise PassengerMatchError("乘车人选择列表中存在重复项")
        used.add(key)
        record = dict(passenger)
        selected_type = overrides.get(token)
        if selected_type is None:
            selected_type = overrides.get(str(record.get("passenger_name") or ""))
        if selected_type is None:
            selected_type = ticket_type
        if selected_type is not None:
            selected_type = str(selected_type)
            if selected_type not in ("1", "3"):
                raise PassengerMatchError("票种代码只允许 1 或 3")
            if selected_type == "3" and str(record.get("passenger_type", "")) not in ("3", ""):
                raise PassengerMatchError("所选乘车人不符合学生票资格，购票前请改选成人票")
            record["ticket_type"] = selected_type
        chosen.append(record)
    return chosen


def build_passenger_strings(selected, seat_type_code: str):
    """严格对齐 passengerInfo_js.js 的两个乘客字段。"""
    ticket_parts, old_parts = [], []
    for p in selected:
        for field in ("passenger_name", "passenger_id_type_code", "passenger_id_no",
                      "phone_no", "mobile_no", "allEncStr"):
            value = str(p.get(field) or "")
            if "," in value or "_" in value or "\n" in value or "\r" in value:
                raise ProtocolChanged("乘车人字段包含非法分隔符: %s" % field)
        ticket_parts.append(
            "%s,0,%s,%s,%s,%s,%s,%s,%s"
            % (
                seat_type_code,
                p.get("ticket_type") or p.get("passenger_type", "1"),
                p.get("passenger_name", ""),
                p.get("passenger_id_type_code", "1"),
                p.get("passenger_id_no", ""),
                p.get("phone_no") or p.get("mobile_no") or "",
                "N",
                p.get("allEncStr", ""),
            )
        )
        old_parts.append(
            "%s,%s,%s,%s"
            % (
                p.get("passenger_name", ""),
                p.get("passenger_id_type_code", "1"),
                p.get("passenger_id_no", ""),
                p.get("passenger_type", "1"),
            )
        )
    return "_".join(ticket_parts), "_".join(old_parts) + "_"


def check_order(sess: RailSession, token: str, ticket_str: str, old_str: str) -> dict:
    data = {
        "cancel_flag": "2",
        "bed_level_order_num": "000000000000000000000000000000",
        "passengerTicketStr": ticket_str,
        "oldPassengerStr": old_str,
        "tour_flag": "dc",
        "randCode": "",
        "whatsSelect": "1",
        "_json_att": "",
        "REPEAT_SUBMIT_TOKEN": token,
    }
    resp = sess.post(CHECK_URL, data=data, priority="transaction")
    body = read_json(resp, "checkOrderInfo")
    data_obj = body.get("data") or {}
    if not isinstance(data_obj, dict) or not data_obj.get("submitStatus"):
        message = data_obj.get("errMsg") if isinstance(data_obj, dict) else ""
        raise BusinessRejected("订单校验未通过: %s" % (message or "submitStatus=false"), step="check")
    return data_obj


def queue_count(sess: RailSession, extra: dict, ticket: dict, seat_code: str, train_date: str) -> dict:
    data = {
        "train_date": js_date(train_date),
        "train_no": ticket["train_no"],
        "stationTrainCode": ticket["train_code"],
        "seatType": seat_code,
        "fromStationTelecode": ticket.get("from_code", ""),
        "toStationTelecode": ticket.get("to_code", ""),
        "leftTicket": extra["ypInfoDetail"],
        "purpose_codes": "00",
        "train_location": extra.get("train_location") or ticket.get("location_code", ""),
        "isCheckOrderInfo": extra.get("isCheckOrderInfo", "N"),
    }
    resp = sess.post(QUEUE_URL, data=data, priority="transaction")
    body = read_json(resp, "getQueueCount")
    payload = body.get("data")
    return payload if isinstance(payload, dict) else {}


def confirm(sess: RailSession, token: str, ticket_str: str, old_str: str,
            extra: dict, seat_detail: str = "000") -> bool:
    data = {
        "passengerTicketStr": ticket_str,
        "oldPassengerStr": old_str,
        "randCode": "",
        "purpose_codes": "00",
        "key_check_isChange": extra["key_check_isChange"],
        "leftTicketStr": extra["leftTicketStr"],
        "train_location": extra["train_location"],
        "choose_seats": "",
        "seatDetailType": seat_detail,
        "whatsSelect": "1",
        "roomType": "00",
        "dwAll": "N",
        "_json_att": "",
        "REPEAT_SUBMIT_TOKEN": token,
    }
    resp = sess.post(CONFIRM_URL, data=data, priority="transaction")
    body = read_json(resp, "confirmSingleForQueue")
    payload = body.get("data") or {}
    if not isinstance(payload, dict) or not payload.get("submitStatus"):
        message = payload.get("errMsg") if isinstance(payload, dict) else ""
        raise BusinessRejected("确认占座未成立: %s" % (message or "submitStatus=false"), step="confirm")
    return True


def query_unfinished_orders(sess: RailSession):
    resp = sess.post(ORDER_CACHE_URL, data={"_json_att": ""}, priority="transaction")
    body = read_json(resp, "queryMyOrderNoComplete")
    return body.get("data")


def extract_order_ids(value) -> set[str]:
    """从未完成订单响应中递归找出订单号；只认明确的订单号字段。"""
    found: set[str] = set()
    if isinstance(value, dict):
        # 实测 12306「未完成订单」(queryMyOrderNoComplete -> data.orderDBList[])
        # 的订单号字段名是 sequence_no（形如 E315669681）；同时兼容 orderId / orderNo。
        id_fields = {
            "orderid": 0, "order_id": 0,
            "sequence_no": 0, "sequenceno": 0,
            "orderno": 1, "order_no": 1,
        }
        best = None
        for key, item in value.items():
            normalized = str(key).replace("-", "").lower()
            if normalized in id_fields and isinstance(item, (str, int)):
                text = str(item).strip()
                if text and text.lower() not in ("none", "null", "0"):
                    priority = id_fields[normalized]
                    if best is None or priority < best[0]:
                        best = (priority, text)
        if best is not None:
            # 同一订单对象可能同时带 orderId 与 orderNo，只取优先级最高的一项。
            found.add(best[1])
        for key, item in value.items():
            normalized = str(key).replace("-", "").lower()
            if normalized not in id_fields:
                found.update(extract_order_ids(item))
    elif isinstance(value, (list, tuple)):
        for item in value:
            found.update(extract_order_ids(item))
    return found


def query_unfinished_ids(sess: RailSession) -> set[str]:
    return extract_order_ids(query_unfinished_orders(sess))


def last_queue_message(sess: RailSession) -> str:
    try:
        data = query_unfinished_orders(sess)
    except Exception:
        return ""
    if not isinstance(data, dict):
        return ""
    dto = data.get("orderCacheDTO") or {}
    msg = dto.get("message") if isinstance(dto, dict) else ""
    if isinstance(msg, dict):
        return str(msg.get("message") or "")
    return str(msg or "")


def wait_order(
    sess: RailSession, token: str = "", timeout: float = 120.0,
    *, min_poll_interval: float = 0.5,
) -> str:
    """轮询订单号；网络抖动继续等，超时抛出 OrderUncertain。"""
    deadline = time.monotonic() + max(1.0, float(timeout))
    floor = max(0.05, float(min_poll_interval))
    last_problem = ""
    while time.monotonic() < deadline:
        params = {
            "random": str(int(time.time() * 1000)),
            "tourFlag": "dc",
        }
        try:
            resp = sess.get(WAIT_URL, params=params, priority="transaction")
            body = read_json(resp, "queryOrderWaitTime")
        except AuthExpired:
            raise
        except (RateLimited, TransientNetworkError) as exc:
            last_problem = str(exc)
            time.sleep(min(2.0, max(0.2, deadline - time.monotonic())))
            continue
        except BusinessRejected:
            # 排队状态查询本身返回业务失败，仅凭该响应不足以断定订单不存在。
            raise

        data = body.get("data") or {}
        if not isinstance(data, dict):
            data = {}
        if data.get("orderId"):
            return str(data["orderId"])
        try:
            wait_time = int(data.get("waitTime"))
        except (TypeError, ValueError):
            wait_time = 1
        if wait_time == -1:
            message = last_queue_message(sess)
            raise QueueEndedWithoutOrder(
                "排队结束但未生成订单%s" % ("：" + message if message else ""), step="wait"
            )
        if wait_time == -100:
            time.sleep(max(1.0, floor))
            continue
        # waitTime=0 时按最小轮询间隔快速复查；正整数仍尊重服务端建议的等待秒数。
        suggested = float(wait_time) if wait_time else 0.0
        if suggested <= 0:
            suggested = floor
        time.sleep(max(floor, min(suggested, 5.0)))
    raise OrderUncertain(
        "等待分配席位超时%s" % ("（最后一次错误：%s）" % last_problem if last_problem else "")
    )


def probe_order_wait_once(sess: RailSession) -> tuple[str, str]:
    """等待分配超时后的有界单次确认（只发一次 queryOrderWaitTime）。

    只有在服务端给出明确结论时才返回可改变状态的结果：
    - ("ordered", order_id)：data.orderId 非空；
    - ("no_order", message)：data.waitTime == -1（排队结束且明确未生成订单）；
    - ("pending", detail)：其余情况（仍然排队/字段缺失），调用方必须保持待核对。
    网络/限流/解析等异常向上抛出，由调用方按“不明确”处理。
    """
    params = {
        "random": str(int(time.time() * 1000)),
        "tourFlag": "dc",
    }
    resp = sess.get(WAIT_URL, params=params, priority="transaction")
    body = read_json(resp, "queryOrderWaitTime")
    data = body.get("data") or {}
    if not isinstance(data, dict):
        data = {}
    order_id = data.get("orderId")
    if order_id:
        return "ordered", str(order_id)
    try:
        wait_time = int(data.get("waitTime"))
    except (TypeError, ValueError):
        wait_time = None
    if wait_time == -1:
        message = last_queue_message(sess)
        return "no_order", message
    if wait_time is None:
        return "pending", "waitTime 缺失"
    return "pending", "waitTime=%s" % wait_time


def result_order(sess: RailSession, token: str, sequence_no: str) -> dict:
    resp = sess.post(
        RESULT_URL,
        data={
            "orderSequence_no": sequence_no,
            "_json_att": "",
            "REPEAT_SUBMIT_TOKEN": token,
        },
        priority="transaction",
    )
    return read_json(resp, "resultOrderForDcQueue")
