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


class _NeedVisible(Exception):
    """无头模式遇到必须人工看窗口的环节（二次验证/没截到二维码），应改用可见窗口重来一次。"""


def _public(data: dict, include_qrcode: bool = True) -> dict:
    """去掉内部字段（_t0 等），得到能直接回给前端的视图。"""
    out = {k: v for k, v in data.items() if not k.startswith("_")}
    if not include_qrcode:
        out.pop("qrcode", None)
    return out


def get_state(account_id: int) -> dict:
    with _LOCK:
        cur = _STATE.get(account_id)
        if not cur:
            return {"status": "idle", "message": "", "qrcode": "", "elapsed": 0}
        data = dict(cur)
    if data.get("status") in ("running", "waiting") and data.get("_t0"):
        data["elapsed"] = int(time.time() - data["_t0"])
    return _public(data)


def all_states() -> list[dict]:
    """全局提醒轮询用的轻量快照：只返回进行中的登录，不含二维码大图。"""
    now = time.time()
    out: list[dict] = []
    with _LOCK:
        for account_id, cur in _STATE.items():
            if cur.get("status") not in ("running", "waiting"):
                continue
            item = _public(dict(cur), include_qrcode=False)
            item["account_id"] = account_id
            t0 = cur.get("_t0")
            item["elapsed"] = int(now - t0) if t0 else 0
            out.append(item)
    return sorted(out, key=lambda x: x["account_id"])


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


def start(account_row, show_window: bool = False) -> dict:
    """启动一次登录。

    默认后台静默（无头），二维码回传到网页上显示；只有遇到二次验证或没截到
    二维码时，才会自动切换到可见浏览器窗口，避免窗口打扰主界面。
    show_window=True 则始终弹出窗口运行。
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
            "needs_verify": False,
            "platform": account_row["platform"],
            "alias": account_row["alias"],
            "display_name": account_row["display_name"],
            "show_window": show_window,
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
    """清理该账号留在 cookies 目录里的临时二维码图片（按账号文件名前缀限定，避免误删同平台其他账号的）。"""
    from pathlib import Path
    path = Path(account_file)
    for f in path.parent.glob(f"{path.stem}_*login_qrcode*.png"):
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


async def _attempt(platform: str, alias: str, account_file: str, account_id: int,
                   visible: bool) -> dict:
    """跑一次登录（无头或有头），返回上游结果字典。

    无头模式下若发现必须人工介入（二次验证 / 没截到二维码），会立刻中止浏览器并
    抛出 _NeedVisible，由外层改用可见窗口重来一次。
    """
    flags = {"qr": False, "verify": False, "no_qr": False}

    def on_qrcode(info: dict) -> None:
        data_url = (info or {}).get("image_data_url") or ""
        if data_url:
            flags["qr"] = True
            _set(account_id, status="waiting", qrcode=data_url, needs_verify=False,
                 message="请用手机扫码并在手机上确认登录")
        elif not visible:
            flags["no_qr"] = True
            _set(account_id, message="未能自动截取二维码，正在切换到可见浏览器窗口…")
        else:
            _set(account_id, message="未截取到二维码，请在弹出的浏览器窗口中查看并扫码")

    def on_status(info: dict) -> None:
        # 登录过程中的非二维码提示（加载中 / 需要短信验证等）。不能清空 qrcode：
        # 抖音要求二次验证时二维码仍然有效，用户完成验证后要能接着扫码确认。
        info = info or {}
        msg = info.get("message") or ""
        state = info.get("state")
        if msg:
            _set(account_id, message=msg, cancelling=False,
                 needs_verify=(state == "verify"))
        if not visible:
            if state == "verify":
                flags["verify"] = True
            elif state == "browser_qr":
                flags["no_qr"] = True

    if platform == "douyin":
        from uploader.douyin_uploader.main import douyin_setup
        # force_login=True：用户既然点了「扫码登录」，就按重新登录处理，
        # 不必先做一次慢速 cookie_auth 探测（旧 cookie 还没失效时那会白等）。
        coro = douyin_setup(account_file, handle=True, return_detail=True,
                            qrcode_callback=on_qrcode, headless=not visible,
                            status_callback=on_status, force_login=True)
    elif platform == "tencent":
        from uploader.tencent_uploader.main import tencent_setup
        coro = tencent_setup(account_file, handle=True, return_detail=True,
                             qrcode_callback=on_qrcode, headless=not visible, force_login=True)
    elif platform == "kuaishou":
        from uploader.ks_uploader.main import ks_setup
        coro = ks_setup(account_file, handle=True, return_detail=True,
                        qrcode_callback=on_qrcode, headless=not visible)
    elif platform == "xiaohongshu":
        from uploader.xiaohongshu_uploader.main import xiaohongshu_setup
        coro = xiaohongshu_setup(account_file, handle=True, return_detail=True,
                                 qrcode_callback=on_qrcode, headless=not visible)
    elif platform == "bilibili":
        # B站不走浏览器，直接调 TV 扫码接口，无需窗口
        coro = _bili_login(account_file, on_qrcode)
    elif platform == "toutiao":
        from uploader.toutiao_uploader.main import toutiao_setup
        # force_login：用户点的是「扫码登录」，不要再花 5~8 秒先探一次旧 cookie
        coro = toutiao_setup(account_file, handle=True, return_detail=True,
                             qrcode_callback=on_qrcode, headless=not visible, force_login=True)
    elif platform == "weibo":
        from uploader.weibo_uploader.main import weibo_setup
        coro = weibo_setup(account_file, handle=True, return_detail=True,
                           qrcode_callback=on_qrcode, headless=not visible, force_login=True)
    else:
        raise RuntimeError(
            f"{platform} 不支持网页扫码登录，请在本机终端执行 sau {platform} login --account {alias}"
        )

    # 用轮询代替 wait_for：用户可能中途点「取消」，也可能二维码已过期想立刻重来，
    # 单纯 wait_for 只能干等满 5 分钟。
    task = asyncio.ensure_future(coro)
    deadline = time.time() + LOGIN_TIMEOUT
    qr_deadline = time.time() + 30   # 无头且 30 秒内没拿到二维码 → 多半截不到，需可见窗口
    while True:
        done, _ = await asyncio.wait({task}, timeout=0.3)
        if done:
            return task.result()
        if _cancelled(account_id):
            await _abort(task)
            raise _Cancelled()
        if not visible:
            if flags["verify"] or flags["no_qr"] or (not flags["qr"] and time.time() > qr_deadline):
                await _abort(task)
                raise _NeedVisible()
        if time.time() > deadline:
            await _abort(task)
            raise asyncio.TimeoutError()


async def _login(platform: str, alias: str, account_id: int, visible: bool) -> None:
    from sau_commands.arguments import resolve_account_file

    account_file = str(resolve_account_file(platform, alias))

    # 登录与发布互斥：拿不到锁说明队列在忙，直接回退，不让前端无限转圈
    if not publisher.platform_lock(platform).acquire(timeout=LOGIN_TIMEOUT):
        _set(account_id, status="failed", message="发布队列正忙，请稍后再试")
        return
    try:
        _set(account_id, message="正在打开登录页并获取二维码…")
        while True:
            try:
                result = await _attempt(platform, alias, account_file, account_id, visible)
                break
            except _NeedVisible:
                _cleanup_qrcode_files(account_file)
                visible = True
                _set(account_id, status="running", qrcode="", needs_verify=True,
                     show_window=True,
                     message="该平台需要人工操作（二次验证或未截到二维码），已切换到可见浏览器窗口…")
                db.audit("system", "扫码登录", f"{platform}/{alias}",
                         "无头模式需人工介入，切换到可见窗口")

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

        # 扫码登录成功（浏览器已跳转到登录后页面、cookie 已落盘）即视为完成。
        # 以前这里还会再开一个无头浏览器跑一次在线校验，通过后才显示"可以发布"，
        # 实测固定多花 ~7 秒，而扫码登录成功几乎都意味着可用，得不偿失。
        # 改为：不再即时校验，直接把状态落到"已登录·待校验"——清空上一次的校验结论
        # （避免残留的 ok=0 让它错误地显示"已失效"），交给后台定时自动校验补上
        # "能否发布"的最终结论。
        db.execute(
            "UPDATE accounts SET last_check_at=NULL, last_check_ok=NULL WHERE id=?",
            (account_id,),
        )
        _set(account_id, status="success", qrcode="", cancelling=False,
             needs_verify=False,
             message="登录成功，可以发布（已跳过即时校验，后台会定期自动校验可用性）。")
        db.audit("system", "扫码登录", f"{platform}/{alias}", "成功（已跳过即时在线校验）")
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
