"""B站网页扫码登录：复刻 biliup 使用的 B站 TV 端扫码接口。

背景：仓库的 B站登录走外部 biliup.exe login，它强制要求真实终端（isatty），
网页后端直接调用会报 `IO error: not a terminal` 且不生成任何文件。所以网页端
一直没法代跑 B站登录，别人也就没法“通过链接登录 B站”。

这里绕开那个限制：直接请求 B站 TV 扫码接口（和 biliup 内部用的是同一套），
把接口返回的扫码 url 用 segno 画成二维码回传到网页。别人在自己的手机上用
B站 App 扫码确认即可，不需要任何人碰服务器终端。

登录成功时接口直接返回 cookie_info / sso / token_info，正好就是 biliup 账号
文件的结构，落盘后 `biliup renew` / `upload` 照常可用。
"""
from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from urllib.parse import urlencode

import requests
import segno

# 与 biliup 相同的 TV 端 appkey/appsec，接口固定值，不是账号凭证
_APPKEY = "4409e2ce8ffd12b8"
_APPSEC = "59b43e04ad6965f34319062b478f83dd"
_AUTH_URL = "https://passport.bilibili.com/x/passport-tv-login/qrcode/auth_code"
_POLL_URL = "https://passport.bilibili.com/x/passport-tv-login/qrcode/poll"
_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")

# 轮询返回码：0 成功；86039 尚未在手机上确认；其余视为过期/失败
_CODE_PENDING = 86039


class BiliLoginError(RuntimeError):
    """B站登录流程失败。调用方应把该次登录判为失败并清理二维码。"""


def _sign(form: dict) -> str:
    """接口签名：对 urlencoded(不含 sign) 末尾追加 appsec 再取 md5。

    与 biliup 的 Credential::sign 完全一致；表单里键恰好按字典序排列
    （appkey < auth_code/local_id < ts），所以插入序即签名序。
    """
    raw = urlencode(list(form.items()))
    return hashlib.md5((raw + _APPSEC).encode()).hexdigest()


def new_qr() -> dict:
    """申请一个扫码二维码，返回 {url, auth_code}。"""
    form = {"appkey": _APPKEY, "local_id": "0", "ts": str(int(time.time()))}
    form["sign"] = _sign(form)
    try:
        resp = requests.post(_AUTH_URL, data=form, headers={"User-Agent": _UA}, timeout=15)
        payload = resp.json()
    except Exception as exc:                      # noqa: BLE001
        raise BiliLoginError(f"获取二维码失败：{exc}")
    if payload.get("code") != 0:
        raise BiliLoginError(f"获取二维码失败：{payload.get('message') or payload}")
    data = payload.get("data") or {}
    if not data.get("url") or not data.get("auth_code"):
        raise BiliLoginError("获取二维码失败：接口未返回 url/auth_code")
    return {"url": data["url"], "auth_code": data["auth_code"]}


def render_qr(url: str) -> str:
    """把扫码 url 画成 PNG 二维码，返回 data:image/png;base64,...。"""
    return segno.make(url).png_data_uri(scale=6, border=2)


def poll(auth_code: str) -> dict:
    """查询一次扫码结果。

    返回 {"state": "pending"|"success"|"expired"}；success 时附带 data
    （即 biliup 账号文件所需的 cookie_info/sso/token_info）。
    """
    form = {"appkey": _APPKEY, "auth_code": auth_code,
            "local_id": "0", "ts": str(int(time.time()))}
    form["sign"] = _sign(form)
    try:
        resp = requests.post(_POLL_URL, data=form, headers={"User-Agent": _UA}, timeout=15)
        payload = resp.json()
    except Exception as exc:                      # noqa: BLE001
        # 网络抖动不应立刻判失败，交给上层下一轮再试
        return {"state": "pending", "message": f"轮询异常：{exc}"}

    code = payload.get("code")
    data = payload.get("data")
    if code == 0 and isinstance(data, dict):
        return {"state": "success", "data": data}
    if code == _CODE_PENDING:
        return {"state": "pending"}
    return {"state": "expired", "message": payload.get("message") or f"code={code}"}


def _account_doc(data: dict) -> dict:
    """把登录接口返回的 data 规整成 biliup 账号文件结构。"""
    return {
        "cookie_info": data.get("cookie_info") or {"cookies": [], "domains": []},
        "sso": data.get("sso") or [],
        "token_info": data.get("token_info") or {},
        "platform": "BiliTV",
    }


def write_account_file(path: str | Path, data: dict) -> Path:
    """把登录结果原子写入账号文件，供 biliup renew/upload 读取。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(
        json.dumps(_account_doc(data), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    tmp.replace(path)
    return path
