# -*- coding: utf-8 -*-
"""12306 扫码登录与账号探活。"""
from __future__ import annotations

import argparse
import base64
import logging
import os
import sys
import time

from credentials import (
    ACCOUNTS_DIR, archive_account, list_accounts, make_account_identity,
    normalize_account_identity, read_account_identity, safe_account_name,
    save_account_cookie,
    save_account_identity,
)
from errors import (
    AccountBindingError, AccountSlotMismatchError, AuthExpired, BusinessRejected,
    DuplicateAccountError, ProtocolChanged, TicketError,
)
from logging_utils import redact_text
from session import RailSession, read_html, read_json
from runtime_paths import app_dir

HERE = app_dir()
logger = logging.getLogger("ticket12306.login_qr")
PASSPORT = "https://kyfw.12306.cn/passport/web"
CREATE_URL = PASSPORT + "/create-qr64"
CHECK_URL = PASSPORT + "/checkqr"
AUTH_URL = PASSPORT + "/auth/uamtk"
AUTH_STATIC_URL = PASSPORT + "/auth/uamtk-static"
CLIENT_URL = "https://kyfw.12306.cn/otn/uamauthclient"
VERIFY_URL = "https://kyfw.12306.cn/otn/index/initMy12306"
PASSENGER_API = "https://kyfw.12306.cn/otn/passengers/query"
ACCOUNT_INFO_API = "https://kyfw.12306.cn/otn/modifyUser/initQueryUserInfoApi"

STATE_WAITING = "waiting"
STATE_SCANNED = "scanned"
STATE_EXPIRED = "expired"
STATE_OK = "ok"
_CODE_STATE = {"0": STATE_WAITING, "2": STATE_OK, "3": STATE_EXPIRED, "4": STATE_SCANNED}


def accounts_dir() -> str:
    os.makedirs(ACCOUNTS_DIR, exist_ok=True)
    return ACCOUNTS_DIR


def _contact_names(sess: RailSession) -> list[str]:
    names: list[str] = []
    seen: set[str] = set()
    for page in range(1, 21):
        resp = sess.post(
            PASSENGER_API,
            data={"pageIndex": str(page), "pageSize": "50"},
            priority="transaction",
        )
        body = read_json(resp, "读取联系人")
        data = body.get("data") or {}
        if not isinstance(data, dict):
            break
        rows = data.get("datas")
        if rows is None:
            rows = data.get("data")
        if not isinstance(rows, list):
            break
        for row in rows:
            if isinstance(row, dict):
                name = str(row.get("passenger_name") or "").strip()
                if name and name not in seen:
                    seen.add(name)
                    names.append(name)
        if len(rows) < 50:
            break
    return names


def contact_names(sess: RailSession) -> list[str]:
    """公开的只读联系人姓名读取，供开售预热做乘车人预检。"""
    return _contact_names(sess)


def _refresh_login_ticket(sess: RailSession) -> bool:
    """用现有 uamtk 刷新登录票据；成功时 sess 的 CookieJar 已收到新 tk/uamtk。"""
    try:
        resp = sess.post(
            AUTH_STATIC_URL, data={"appid": "otn"}, priority="transaction"
        )
        body = read_json(resp, "刷新登录票据", require_status=False)
        newapptk = body.get("newapptk")
        if str(body.get("result_code")) != "0" or not newapptk:
            return False
        resp2 = sess.post(CLIENT_URL, data={"tk": newapptk}, priority="transaction")
        body2 = read_json(resp2, "确认登录票据", require_status=False)
        return str(body2.get("result_code")) == "0"
    except AuthExpired:
        return False


def verify_cookie(cookie: str, *, return_cookie: bool = False):
    """探活 Cookie；返回 (是否登录, 联系人姓名列表[, 刷新后的 Cookie])。

    若联系人接口提示登录失效，先尝试用 uamtk 刷新登录票据再复查；刷新成功时
    第三个返回值是包含新 tk/uamtk 的 Cookie 串，供调用方加密持久化。
    """
    sess = RailSession(cookie, background_interval=1.2, transaction_interval=0.5)
    try:
        sess.bootstrap()
        names = []
        logged = False
        try:
            names = _contact_names(sess)
            logged = True
        except (AuthExpired, BusinessRejected):
            try:
                if _refresh_login_ticket(sess):
                    names = _contact_names(sess)
                    logged = True
            except (AuthExpired, BusinessRejected):
                logged = False
        if not logged:
            return (False, [], cookie) if return_cookie else (False, [])
        refreshed = sess.cookie_header() or cookie
        if return_cookie:
            return True, names, refreshed
        return True, names
    finally:
        sess.close()


def _fetch_account_identity(sess: RailSession) -> dict:
    """读取当前已登录 12306 账号的用户 ID，并转换为本地不可逆身份指纹。"""
    resp = sess.get(ACCOUNT_INFO_API, priority="transaction")
    body = read_json(resp, "读取登录账号")
    data = body.get("data")
    user_dto = data.get("userDTO") if isinstance(data, dict) else None
    user_id = str((user_dto or {}).get("user_id") or "").strip() if isinstance(user_dto, dict) else ""
    if not user_id:
        raise ProtocolChanged("读取登录账号：响应缺少账号唯一标识")
    return make_account_identity(user_id)


def identify_cookie(cookie: str) -> dict | None:
    """返回已保存 Cookie 对应的账号身份指纹；登录态失效时返回 None。"""
    if not str(cookie or "").strip():
        return None
    sess = RailSession(cookie, background_interval=1.2, transaction_interval=0.5)
    try:
        sess.bootstrap()
        try:
            return _fetch_account_identity(sess)
        except AuthExpired:
            # 旧 Cookie 可能只缺少可刷新的登录票据；先续票据再确认一次。
            try:
                if not _refresh_login_ticket(sess):
                    return None
                return _fetch_account_identity(sess)
            except AuthExpired:
                return None
    finally:
        sess.close()


def resolve_account_identity(name: str, cookie: str) -> dict | None:
    """为旧版未记录身份的账号补写本地指纹；仅成功的在线会话可确认。"""
    stored = read_account_identity(name)
    if stored is not None:
        return stored
    identity = identify_cookie(cookie)
    if identity is not None:
        save_account_identity(name, identity)
    return identity


def save_logged_in_account(name: str, cookie: str, identity: dict | None) -> str:
    """按 1:1 关系保存：同一 12306 账号不能占多个本地名，一个本地名也不能改绑。"""
    target = safe_account_name(name)
    normalized = normalize_account_identity(identity)
    if normalized is None:
        raise AccountBindingError("登录成功但未能确认 12306 账号唯一标识，账号未保存，请重新扫码")

    target_identity = read_account_identity(target)
    if target_identity is not None and target_identity["account_key"] != normalized["account_key"]:
        raise AccountSlotMismatchError(target)

    expired_legacy: list[str] = []
    for existing_name, existing_cookie in list_accounts():
        if existing_name == target:
            continue
        existing_identity = read_account_identity(existing_name)
        if existing_identity is None:
            existing_identity = identify_cookie(existing_cookie)
            if existing_identity is not None:
                save_account_identity(existing_name, existing_identity)
            else:
                expired_legacy.append(existing_name)
        if existing_identity is not None and existing_identity["account_key"] == normalized["account_key"]:
            raise DuplicateAccountError(existing_name, target)

    saved_path = save_account_cookie(target, cookie, identity=normalized)
    # 旧版没有身份指纹且登录态已失效的缓存无法再用于登录，成功保存新会话后归档，
    # 避免它们以后再次被当成新的“账号2 / 账号3”。归档保留原文件以便恢复。
    for stale_name in expired_legacy:
        try:
            backup = archive_account(stale_name, reason="expired-legacy")
            if backup:
                logger.info("已归档登录失效且无身份记录的旧本地账号「%s」到 %s", stale_name, backup)
        except OSError as exc:
            logger.warning("归档旧本地账号「%s」失败：%s", stale_name, redact_text(exc))
    return saved_path


class QrLogin:
    """一次扫码登录的状态机：匿名生成二维码，扫码确认后换取会话 Cookie。"""

    def __init__(self):
        self.sess = RailSession("", background_interval=0.5, transaction_interval=0.4)
        self.sess.bootstrap()
        self.uuid = None
        self.image_b64 = None

    def close(self) -> None:
        self.sess.close()

    def create(self) -> dict:
        resp = self.sess.get(CREATE_URL, params={"appid": "otn"}, priority="transaction")
        body = read_json(resp, "生成登录二维码", require_status=False)
        if str(body.get("result_code")) != "0":
            raise TicketError("生成二维码失败（result_code=%s）" % redact_text(body.get("result_code")))
        self.uuid = body.get("uuid")
        self.image_b64 = body.get("image")
        if not self.uuid or not self.image_b64:
            raise TicketError("生成二维码的响应缺少 uuid 或 image")
        return {"uuid": self.uuid, "image_b64": self.image_b64}

    def poll(self) -> dict:
        if not self.uuid:
            raise TicketError("尚未生成二维码")
        resp = self.sess.get(
            CHECK_URL, params={"uuid": self.uuid, "appid": "otn"}, priority="transaction"
        )
        body = read_json(resp, "查询扫码状态", require_status=False)
        code = str(body.get("result_code"))
        return {"state": _CODE_STATE.get(code, STATE_WAITING), "code": code}

    def exchange(self) -> dict:
        resp = self.sess.post(AUTH_URL, data={"appid": "otn"}, priority="transaction")
        body = read_json(resp, "auth/uamtk", require_status=False)
        if str(body.get("result_code")) != "0" or not body.get("newapptk"):
            raise TicketError("auth/uamtk 未完成（result_code=%s）" % redact_text(body.get("result_code")))
        newapptk = body["newapptk"]

        resp2 = self.sess.post(CLIENT_URL, data={"tk": newapptk}, priority="transaction")
        body2 = read_json(resp2, "uamauthclient", require_status=False)
        if str(body2.get("result_code")) != "0":
            raise TicketError("uamauthclient 未完成（result_code=%s）" % redact_text(body2.get("result_code")))

        logged = False
        try:
            _contact_names(self.sess)
            logged = True
        except TicketError:
            try:
                html = read_html(self.sess.get(VERIFY_URL, priority="transaction"), "验证登录态")
                logged = "退出" in html
            except TicketError:
                logged = False
        identity = _fetch_account_identity(self.sess) if logged else None
        return {
            "username": str(body2.get("username") or ""),
            "cookie": self.sess.cookie_header(),
            "logged": logged,
            "identity": identity,
        }


def main() -> int:
    parser = argparse.ArgumentParser(description="12306 扫码登录")
    parser.add_argument(
        "--name", default="账号1",
        help="本地账号名（每个 12306 账号只能绑定一个本地账号）",
    )
    parser.add_argument("--timeout", type=int, default=180)
    args = parser.parse_args()

    qr = QrLogin()
    qr_path = None
    try:
        info = qr.create()
        png = base64.b64decode(info["image_b64"])
        qr_path = os.path.join(accounts_dir(), "qr_%s.png" % safe_account_name(args.name))
        with open(qr_path, "wb") as fh:
            fh.write(png)
        print("二维码已保存：%s" % qr_path)
        try:
            os.startfile(qr_path)
        except Exception:
            print("请手动打开上面的 PNG 用 12306 App 扫码")
        print("请用 12306 App 扫码并确认登录 ...")

        deadline = time.monotonic() + max(1, args.timeout)
        last_state = None
        while time.monotonic() < deadline:
            result = qr.poll()
            state = result["state"]
            if state != last_state:
                print("  状态:", state)
                last_state = state
            if state == STATE_OK:
                exchange = qr.exchange()
                path = save_logged_in_account(args.name, exchange["cookie"], exchange.get("identity"))
                print("登录成功：%s -> %s" % (exchange["username"] or args.name, path))
                print("校验登录态:", "有效" if exchange["logged"] else "未确认")
                return 0 if exchange["logged"] else 1
            if state == STATE_EXPIRED:
                print("二维码已过期，请重新运行本命令")
                return 1
            time.sleep(2)
        print("等待扫码超时")
        return 1
    except Exception as exc:
        print("[error] 扫码登录失败：%s" % redact_text(exc), file=sys.stderr)
        return 1
    finally:
        qr.close()
        if qr_path and os.path.exists(qr_path):
            try:
                os.remove(qr_path)
            except OSError:
                pass


if __name__ == "__main__":
    sys.exit(main())
