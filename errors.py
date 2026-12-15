# -*- coding: utf-8 -*-
"""统一异常体系：让“可重试、需重登、待核对”在调用链上保持可区分。"""
from __future__ import annotations


class TicketError(Exception):
    """项目内可预期错误的基类。"""


class ConfigError(TicketError):
    pass


class PassengerMatchError(TicketError):
    pass


class ProtocolChanged(TicketError):
    pass


class EndpointUnavailable(TicketError):
    pass


class TransientNetworkError(TicketError):
    pass


class RateLimited(TicketError):
    def __init__(self, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


class AuthExpired(TicketError):
    """登录态明确失效。调用方应立即停止重试并要求重新登录。"""


# 兼容旧模块名
AuthError = AuthExpired


class BusinessRejected(TicketError):
    """服务端明确返回业务失败；通常只表示本次提交未成立。"""

    def __init__(self, message: str, step: str = ""):
        super().__init__(message)
        self.step = step


class QueueEndedWithoutOrder(BusinessRejected):
    """queryOrderWaitTime 明确返回 waitTime=-1，排队结束且未生成订单。"""


class OrderUncertain(TicketError):
    """确认占座请求已发出但结果不明确，必须先核对，禁止直接重提。"""

    def __init__(self, message: str, order_ids: tuple[str, ...] | None = None):
        super().__init__(message)
        self.order_ids = tuple(order_ids or ())


class OrderStateError(TicketError):
    pass


class OrderDeadlineExceeded(TicketError):
    """交易链路在确认占座前已超过时间预算，本次可安全放弃。"""
