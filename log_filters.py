# -*- coding: utf-8 -*-
"""运行日志页过滤规则（纯函数，供 GUI 日志页与单测共用）。"""
from __future__ import annotations

CATEGORIES = ("全部", "命中与下单", "错误/失败", "告警/退避", "账号/登录")

_HIT_WORDS = ("命中", "下单", "占座", "余票可购", "提交", "订单", "confirmSingleForQueue", "submitOrderRequest")
_ERROR_WORDS = ("失败", "异常", "失效", "错误")
_WARN_WORDS = ("警告", "退避", "冷却", "重试", "待核对")
_ACCOUNT_WORDS = ("登录", "账号", "保活", "cookie", "扫码")


def line_matches(line: str, keyword: str = "", category: str = "全部") -> bool:
    """判断一行日志是否通过「关键词 + 类别」过滤。"""
    text = str(line or "")
    if category and category != "全部":
        if category == "命中与下单":
            if not any(word in text for word in _HIT_WORDS):
                return False
        elif category == "错误/失败":
            if "ERROR" not in text and not any(word in text for word in _ERROR_WORDS):
                return False
        elif category == "告警/退避":
            if "WARNING" not in text and not any(word in text for word in _WARN_WORDS):
                return False
        elif category == "账号/登录":
            lowered = text.lower()
            if not any(word in lowered for word in _ACCOUNT_WORDS):
                return False
    needle = str(keyword or "").strip().lower()
    if needle and needle not in text.lower():
        return False
    return True


def filter_lines(lines, keyword: str = "", category: str = "全部") -> list[str]:
    return [line for line in (lines or []) if line_matches(line, keyword, category)]
