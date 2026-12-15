# -*- coding: utf-8 -*-
import json

import requests


def make_response(*, status=200, json_body=None, text=None, headers=None,
                  url="https://kyfw.12306.cn/otn/test"):
    resp = requests.Response()
    resp.status_code = status
    resp.url = url
    resp.headers.update(headers or {})
    if json_body is not None:
        resp._content = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
        resp.headers.setdefault("Content-Type", "application/json; charset=utf-8")
    else:
        resp._content = (text if text is not None else "").encode("utf-8")
    resp.encoding = "utf-8"
    return resp


def make_ticket_field_row(train_code="G1", train_no="5l000G1", can_buy="Y",
                          secret="abc%2Bdef", seat_overrides=None):
    fields = [""] * 40
    fields[0] = secret
    fields[2] = train_no
    fields[3] = train_code
    fields[6] = "VNP"
    fields[7] = "AOH"
    fields[8] = "09:00"
    fields[9] = "13:28"
    fields[10] = "04:28"
    fields[11] = can_buy
    fields[13] = "2099-01-02"
    fields[15] = "H7"
    fields[16] = "01"
    fields[17] = "02"
    fields[21] = "0"
    fields[23] = "0"
    fields[24] = "0"
    fields[25] = "0"
    fields[26] = "0"
    fields[28] = "0"
    fields[29] = "0"
    fields[30] = "3"
    fields[31] = "2"
    fields[32] = "0"
    fields[33] = "0"
    fields[35] = "OM9"
    for index, value in (seat_overrides or {}).items():
        fields[index] = str(value)
    return "|".join(fields)
