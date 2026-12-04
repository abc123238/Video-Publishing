"""网页端扫码登录。

上游 douyin_setup / tencent_setup 支持 qrcode_callback，会回传
{"image_path": ..., "image_data_url": "data:image/png;base64,..."}。

于是这里在后台线程里驱动登录流程，把二维码交给前端显示：同事用手机扫码即可，
不需要任何人在服务器上敲命令。登录期间与该平台发布共用同平台锁，避免两个
浏览器实例同时操作同一个 cookie 文件（不同平台之间互不影响，可以并行）。
"""
from __future__ import annotations

import asyncio
import contextlib
import threading
import time

from . import db, publisher

LOGIN_TIMEOUT = 300          # 二维码有效期有限，5 分钟足够
_LOCK = threading.Lock()
_STATE: dict[int, dict] = {}
_CANCEL: dict[int, bool] = {}


class _Cancelled(Exception):
    """用户在页面上点了「取消登录」。"""


def get_state(account_id: int) -> dict:
    with _LOCK:
        cur = _STATE.get(account_id)
        if not cur:
            return {"status": "idle", "message": "", "qrcode": "", "elapsed": 0}
        data = dict(cur)
    if data.get("status") in ("running", "waiting") and data.get("_t0"):
        data["elapsed"] = int(time.time() - data["_t0"])
    data.pop("_t0", None)
    return data


def _set(account_id: int, **kw) -> None:
    with _LOCK:
        cur = _STATE.setdefault(account_id, {})
        cur.update(kw)


def _cancelled(account_id: int) -> bool:
    with _LOCK:
        return bool(_CANCEL.get(account_id))


def cancel(account_id: int) -> dict:
    """请求中断当前登录。

    不立刻改状态、也不立刻放锁：后台协程被取消后会在 finally 里统一清理
    浏览器和平台锁，这里只打标记并让页面显示「正在取消」。
    否则先放锁会让新的登录线程和旧线程同时操作 cookies 目录。
    """
    with _LOCK:
        cur = _STATE.get(account_id) or {}
        if cur.get("status") not in ("running", "waiting"):
            return {"ok": False, "message": "当前没有进行中的登录"}
        _CANCEL[account_id] = True
        cur["message"] = "正在取消登录…"
        cur["cancelling"] = True
    return {"ok": True}


def start(account_row, show_window: bool = True) -> dict:
    """启动一次登录。

    默认有头（会弹出一个浏览器窗口）：无头模式下抖音能出二维码，但手机确认后
    页面不会跳转登录态，导致流程一直等到超时。窗口只是用来完成跳转，
    用户仍然扫网页上显示的二维码，登录成功后窗口会自动关闭。
    """
    account_id = account_row["id"]
    with _LOCK:
        cur = _STATE.get(account_id) or {}
        if cur.get("status") in ("running", "waiting"):
            return {"ok": False, "message": "该账号正在登录中，请等待或先点「取消登录」"}
        _CANCEL.pop(account_id, None)
        _STATE[account_id] = {
            "status": "running",
            "message": "正在启动浏览器…",
            "qrcode": "",
            "_t0": time.time(),
        }
    threading.Thread(
        target=_run,
        args=(account_row["platform"], account_row["alias"], account_id, show_window),
        name=f"login-{account_id}",
        daemon=True,
    ).start()
    return {"ok": True}


def _cleanup_qrcode_files(account_file: str) -> None:
    """清理上游留在 cookies 目录里的临时二维码图片。"""
    from pathlib import Path
    folder = Path(account_file).parent
    for f in folder.glob("*login_qrcode*.png"):
        try:
            f.unlink()
        except OSError:
            pass


def _run(platform: str, alias: str, account_id: int, show_window: bool) -> None:
    try:
        asyncio.run(_login(platform, alias, account_id, show_window))
    except Exception as exc:                                  # noqa: BLE001
        _set(account_id, status="failed", message=f"登录流程异常：{exc}", qrcode="")


async def _abort(task: asyncio.Task) -> None:
    """取消后台登录协程并等它真正退出，避免浏览器进程、锁、临时文件残留。"""
    task.cancel()
    with contextlib.suppress(BaseException):
        await task


async def _bili_login(account_file: str, on_qrcode) -> dict:
    """B站扫码登录：轮询 TV 扫码接口，成功后落盘成 biliup 账号文件。

    返回结构与其他平台的 setup 一致（{"success", "message"}），外层就能像
    对待抖音/小红书那样统一处理取消、超时和登录后在线校验。网络请求丢进
    to_thread，避免阻塞事件循环，也保证用户点「取消」时能及时打断。
    """
    from . import bili_login

    qr = await asyncio.to_thread(bili_login.new_qr)
    on_qrcode({"image_data_url": bili_login.render_qr(qr["url"])})

    while True:
        await asyncio.sleep(1.5)
        res = await asyncio.to_thread(bili_login.poll, qr["auth_code"])
        state = res.get("state")
        if state == "success":
            bili_login.write_account_file(account_file, res["data"])
            return {"success": True, "message": "B站登录成功"}
        if state == "expired":
            return {"success": False,
                    "message": f"B站二维码已失效或登录未完成：{res.get('message', '')}".strip()}
        # pending：还没在手机上确认，继续等


async def _login(platform: str, alias: str, account_id: int, show_window: bool) -> None:
    from sau_commands.arguments import resolve_account_file

    account_file = str(resolve_account_file(platform, alias))

    def on_qrcode(info: dict) -> None:
        data_url = (info or {}).get("image_data_url") or ""
        if data_url:
            _set(account_id, status="waiting", qrcode=data_url, needs_verify=False,
                 message="请用手机扫码并在手机上确认登录")

    def on_status(info: dict) -> None:
        # 登录过程中的非二维码提示（加载中 / 需要短信验证等）。不能清空 qrcode：
        # 抖音要求二次验证时二维码仍然有效，用户完成验证后要能接着扫码确认。
        info = info or {}
        msg = info.get("message") or ""
        if msg:
            _set(account_id, message=msg, cancelling=False,
                 needs_verify=(info.get("state") == "verify"))

    # 登录与发布互斥：拿不到锁说明队列在忙，直接回退，不让前端无限转圈
    if not publisher.platform_lock(platform).acquire(timeout=LOGIN_TIMEOUT):
        _set(account_id, status="failed", message="发布队列正忙，请稍后再试")
        return
    try:
        _set(account_id, message="正在打开登录页并获取二维码…")
        if platform == "douyin":
            from uploader.douyin_uploader.main import douyin_setup
            # force_login=True：用户既然点了「扫码登录」，就按重新登录处理，
            # 不必先做一次慢速 cookie_auth 探测（旧 cookie 还没失效时那会白等）。
            coro = douyin_setup(account_file, handle=True, return_detail=True,
                                qrcode_callback=on_qrcode, headless=not show_window,
                                status_callback=on_status, force_login=True)
        elif platform == "tencent":
            from uploader.tencent_uploader.main import tencent_setup
            coro = tencent_setup(account_file, handle=True, return_detail=True,
                                 qrcode_callback=on_qrcode, headless=not show_window)
        elif platform == "kuaishou":
            from uploader.ks_uploader.main import ks_setup
            coro = ks_setup(account_file, handle=True, return_detail=True,
                            qrcode_callback=on_qrcode, headless=not show_window)
        elif platform == "xiaohongshu":
            from uploader.xiaohongshu_uploader.main import xiaohongshu_setup
            coro = xiaohongshu_setup(account_file, handle=True, return_detail=True,
                                     qrcode_callback=on_qrcode, headless=not show_window)
        elif platform == "bilibili":
            # B站不走浏览器，直接调 TV 扫码接口，无需窗口
            coro = _bili_login(account_file, on_qrcode)
        else:
            raise RuntimeError(
                f"{platform} 不支持网页扫码登录，请在本机终端执行 sau {platform} login --account {alias}"
            )

        # 用轮询代替 wait_for：用户可能中途点「取消」，也可能二维码已过期想立刻重来，
        # 单纯 wait_for 只能干等满 5 分钟。
        task = asyncio.ensure_future(coro)
        deadline = time.time() + LOGIN_TIMEOUT
        while True:
            done, _ = await asyncio.wait({task}, timeout=0.3)
            if done:
                result = task.result()
                break
            if _cancelled(account_id):
                await _abort(task)
                raise _Cancelled()
            if time.time() > deadline:
                await _abort(task)
                raise asyncio.TimeoutError()

        ok = bool((result or {}).get("success"))
        message = (result or {}).get("message") or ("登录成功" if ok else "登录未完成")
        if not ok:
            _set(account_id, status="failed", message=message, qrcode="", cancelling=False,
                 needs_verify=False)
            db.execute(
                "UPDATE accounts SET last_check_at=?, last_check_ok=0 WHERE id=?",
                (db.now(), account_id),
            )
            db.audit("system", "扫码登录", f"{platform}/{alias}", message[:200])
            return

        # 扫码成功只代表拿到了 cookie，不代表真的能发布（账号可能未开通视频号、
        # 被风控、需实名等）。趁这里还持有平台锁，立即在线校验一次，用真实结果
        # 决定登录态 —— 否则就会像以前那样直接标成"登录态有效，可以直接发布"，
        # 结果一发就失败，还识别不出来问题。
        _set(account_id, status="waiting", needs_verify=False,
             message="登录成功，正在在线校验能否发布…", cancelling=False)
        valid, detail = publisher.check_account_locked(platform, alias)
        if valid:
            db.execute(
                "UPDATE accounts SET last_check_at=?, last_check_ok=1 WHERE id=?",
                (db.now(), account_id),
            )
            _set(account_id, status="success", qrcode="", cancelling=False,
                 needs_verify=False,
                 message="登录成功，已在线校验通过，可以发布。")
            db.audit("system", "扫码登录", f"{platform}/{alias}", "成功（在线校验通过）")
        else:
            db.execute(
                "UPDATE accounts SET last_check_at=?, last_check_ok=0 WHERE id=?",
                (db.now(), account_id),
            )
            _set(account_id, status="failed", qrcode="", cancelling=False,
                 needs_verify=False,
                 message=(f"扫码登录已拿到凭证，但在线校验未通过，暂时不能发布："
                          f"{(detail or '')[-160:]}"))
            db.audit("system", "扫码登录", f"{platform}/{alias}",
                     f"在线校验未通过：{(detail or '')[:200]}")
    except _Cancelled:
        _set(account_id, status="failed", qrcode="", cancelling=False, needs_verify=False,
             message="已取消本次登录，可以重新扫码")
        db.audit("system", "扫码登录", f"{platform}/{alias}", "用户取消")
    except asyncio.TimeoutError:
        # 超时后必须清掉二维码：那张图早就过期了，留在页面上会让人一直扫不动
        _set(account_id, status="failed", qrcode="", cancelling=False, needs_verify=False,
             message=f"登录超时（{LOGIN_TIMEOUT // 60} 分钟无响应），二维码已过期，请重新扫码")
        db.audit("system", "扫码登录", f"{platform}/{alias}", "超时")
    except Exception as exc:                                  # noqa: BLE001
        _set(account_id, status="failed", message=f"登录失败：{exc}", qrcode="",
             cancelling=False, needs_verify=False)
        db.audit("system", "扫码登录", f"{platform}/{alias}", f"失败：{exc}"[:200])
    finally:
        _cleanup_qrcode_files(account_file)
        with _LOCK:
            _CANCEL.pop(account_id, None)
        publisher.platform_lock(platform).release()
