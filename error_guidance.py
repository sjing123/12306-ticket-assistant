# -*- coding: utf-8 -*-
"""把常见 12306 失败/停止原因翻译成「下一步怎么办」的中文建议（技术细节保留在日志）。"""
from __future__ import annotations

import re

from domain import OUTCOME_AUTH, OUTCOME_EXHAUSTED, OUTCOME_ORDERED, OUTCOME_STOPPED

_RULES = [
    (
        "auth",
        re.compile(r"登录失效|登录态|重新扫码|AuthExpired|\b401\b|未登录|cookie.*失效|cookie.*过期", re.I),
        "登录态已失效：请点右上角「扫码登录」重新登录，再点「检查登录」确认有效后重新开始。",
    ),
    (
        "captcha",
        re.compile(r"验证码|验证页|挑战页|风控|HTML\s*页面|HTML 而非业务\s*JSON|challenge|滑块", re.I),
        "12306 要求验证或返回了风控页：请打开 12306 官方 App/网页完成验证，稍等几分钟再试；程序会自动冷却，不要连续猛点。",
    ),
    (
        "rate_limit",
        re.compile(r"\b429\b|限流|too many requests|rate.?limit|退避冷却", re.I),
        "12306 正在限流（429）：程序会自动退避冷却，请暂时不要频繁重试；持续出现可等几分钟后再开始。",
    ),
    (
        "duplicate",
        re.compile(r"重复购票|重复下单|重复乘车人|同行人|已有订单|已购票|duplicate.*passenger|重复订单", re.I),
        "检测到乘车人重复或已有订单：请先打开 12306 官方订单页核对未完成/已支付订单，避免重复购票或重复付款。",
    ),
    (
        "passenger",
        re.compile(r"乘车人.*(缺失|没有|未选择|不匹配|不在)|联系人.*(没有|缺失)|未配置乘车人|passenger.*(missing|not found|mismatch)", re.I),
        "乘车人信息不匹配：请到「账号管理」检查登录并刷新联系人，确认勾选的姓名、票种与账号联系人一致后再开始。",
    ),
    (
        "not_on_sale",
        re.compile(r"未起售|尚未起售|未到起售|暂不可订|暂不可售|未开售|not.*on.?sale|presale", re.I),
        "目标车次还没起售或暂不可订：请确认开售时间；可继续待命，或在方案库设置预约开售（到点自动待命）。",
    ),
    (
        "no_tickets",
        re.compile(r"无票|余票不足|没有余票|库存不足|已售完|候补|exhausted|sold out|no ticket", re.I),
        "当前没有直接余票（或只有候补）：可以继续蹲守捡漏、打开官方候补页提交候补，或在战报里放宽条件重查。",
    ),
    (
        "network",
        re.compile(r"Timeout|timed out|Connection|ProxyError|网络|连接失败|请求失败|Temporary failure|DNS", re.I),
        "网络请求失败：请检查本机网络/代理后重试；程序已按退避策略处理，不需要反复手动点击。",
    ),
]


def suggest_next_step(text: str = "", outcome_kind: str = "", mode: str = "") -> str:
    """根据状态/结果文本给出简短中文建议；无匹配返回空串。"""
    kind = str(outcome_kind or "").strip().lower()
    if kind == OUTCOME_ORDERED:
        return ""
    if kind == OUTCOME_AUTH:
        return _RULES[0][2]
    if kind == OUTCOME_EXHAUSTED and not text:
        return _RULES[6][2]
    value = str(text or "")
    for _name, pattern, message in _RULES:
        if pattern.search(value):
            return message
    if kind == OUTCOME_EXHAUSTED:
        return "本轮监控次数已用完：可以重新开始，或到方案库设置预约/放宽条件后再试。"
    if kind == OUTCOME_STOPPED and mode:
        return ""
    return ""
