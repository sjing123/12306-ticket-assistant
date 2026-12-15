# -*- coding: utf-8 -*-
"""12306 扫码登录与账号探活。"""
from __future__ import annotations

import argparse
import base64
import os
import sys
import time

from credentials import (
    ACCOUNTS_DIR, account_path, list_accounts, safe_account_name,
    save_account_cookie,
)
from errors import AuthExpired, BusinessRejected, TicketError
from logging_utils import redact_text
from session import RailSession, read_html, read_json
from runtime_paths import app_dir

HERE = app_dir()
PASSPORT = "https://kyfw.12306.cn/passport/web"
CREATE_URL = PASSPORT + "/create-qr64"
CHECK_URL = PASSPORT + "/checkqr"
AUTH_URL = PASSPORT + "/auth/uamtk"
CLIENT_URL = "https://kyfw.12306.cn/otn/uamauthclient"
VERIFY_URL = "https://kyfw.12306.cn/otn/index/initMy12306"
PASSENGER_API = "https://kyfw.12306.cn/otn/passengers/query"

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


def verify_cookie(cookie: str):
    """探活 Cookie；返回 (是否登录, 联系人姓名列表)。网络异常向上抛出。"""
    sess = RailSession(cookie, background_interval=1.2, transaction_interval=0.5)
    try:
        sess.bootstrap()
        try:
            names = _contact_names(sess)
        except (AuthExpired, BusinessRejected):
            return False, []
        return True, names
    finally:
        sess.close()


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
        return {
            "username": str(body2.get("username") or ""),
            "cookie": self.sess.cookie_header(),
            "logged": logged,
        }


def main() -> int:
    parser = argparse.ArgumentParser(description="12306 扫码登录")
    parser.add_argument("--name", default="账号1", help="保存名（写入 cache/accounts/<name>.txt）")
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
                path = save_account_cookie(args.name, exchange["cookie"])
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
