"""内部发布工作台：FastAPI 应用。

职责边界很明确 —— 这里只做「收集素材 + 审批 + 排队」，真正的发布动作
一律交给 social-auto-upload 的 sau CLI 执行，方便上游升级时本文件不用改。
"""
from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import account_state, auth, db, failure, login_flow, publisher
from utils.browser_temp import ensure_browser_temp

# 必须在任何浏览器动作之前执行：机器上 %TEMP% 不可建目录时，Playwright 会在
# mkdtemp 阶段直接 EPERM，导致所有平台的扫码登录/发布都起不来。
ensure_browser_temp()

STATIC_DIR = Path(__file__).resolve().parent / "static"
VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".avi", ".mkv", ".flv", ".webm"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}
PLATFORMS = {
    "douyin": "抖音",
    "tencent": "视频号",
    "kuaishou": "快手",
    "xiaohongshu": "小红书",
    "bilibili": "B站",
    "toutiao": "今日头条",
    "weibo": "微博",
}

# 各平台的规则差异放在服务端，前端只负责展示，避免两边各写一套提示
PLATFORM_INFO = {
    "douyin": {
        "label": "抖音", "title_limit": 55, "cover": "1080×1440（3:4 竖版）",
        "tip": "标题最多 55 字；封面用 3:4 竖版。首次发布或触发风控时会要求短信验证码，"
               "任务详情页会出现填写框。",
    },
    "tencent": {
        "label": "视频号", "title_limit": 16, "cover": "1080×1440（3:4 竖版）",
        "tip": "标题最多 16 字，超出会被平台截断；封面用 3:4 竖版，完整信息放描述里。"
               "标题里别用逗号、顿号、句号等标点：平台判为非法字符后「发表」会被禁用，"
               "系统会自动清理成空格并补足字数。",
    },
    "kuaishou": {
        "label": "快手", "title_limit": 30, "cover": "主体居中的横版或竖版",
        "tip": "标题最多 30 字；封面走 --thumbnail，比例不限，但主体要居中，否则会被裁切。"
               "部分账号首次上传会弹「手机号码验证」，此时任务详情页会出现验证码填写框。",
    },
    "xiaohongshu": {
        "label": "小红书", "title_limit": 20, "cover": "1080×1440（3:4 竖版）",
        "tip": "标题最多 20 字；正文建议 300 字内并带话题标签。竖版 3:4 / 9:16 更容易被推荐。",
    },
    "bilibili": {
        "label": "B站", "title_limit": 80, "cover": "1146×717（16:10 横版）",
        "tip": "标题最多 80 字；必须选投稿分区（tid），投错分区会被限流；"
               "封面走 --thumbnail，建议 16:10 横版。",
    },
    "toutiao": {
        "label": "今日头条", "title_limit": 30, "cover": "1280×720（16:9 横版）",
        "tip": "标题 2–30 字，超出会被截断；简介 400 字内。"
               "发布页的「同步到抖音」会被自动关闭，避免和本工作台的抖音任务重复发布。",
    },
    "weibo": {
        "label": "微博", "title_limit": 30, "cover": "1280×720（16:9 横版，<5MB）",
        "tip": "标题最多 30 字；微博后台把封面设为必填，没上传封面时会自动用视频首帧截一张 "
               "16:9 图顶上，不必每次单独准备。"
               "视频播放需要有视频权限的认证账号，普通账号可能看不到播放量。",
    },
}
SCHEDULE_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$")


def _solo() -> bool:
    """个人单机版：本地打开即用，不需要账号密码。

    本工作台定位为「个人自用」，恒为单机免密模式；配合 run.py 强制只监听
    127.0.0.1，避免无鉴权的发布能力被局域网访问。
    """
    return True


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.init_db()
    # 免密模式下没有登录页，建 bootstrap 管理员只会打印一段根本用不上的随机密码，
    # 反而误导用户，所以直接跳过。
    if not _solo():
        initial_password = auth.ensure_bootstrap_admin()
        if initial_password:
            banner = (
                "=" * 62 + "\n"
                "  首次启动，已创建管理员账号\n"
                "  用户名: admin\n"
                f"  初始密码: {initial_password}\n"
                "  请登录后尽快修改（见 internal_console/README.md）\n"
                + "=" * 62
            )
            print(banner, flush=True)
    else:
        print("[免密模式] 个人单机版已启用，无需登录。仅应监听 127.0.0.1。", flush=True)
    publisher.start()
    yield


app = FastAPI(title="内部视频发布工作台", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


def user_dep(request: Request):
    # 免密模式：任何请求都等同于本机管理员，直接跳过登录。
    # 必须搭配 run.py 的护栏（仅允许 127.0.0.1），否则等于把工作台对全网裸奔。
    if _solo():
        return {"username": "local", "display_name": "本机用户", "role": "admin"}
    return auth.current_user(request)


def _rows(rows) -> list[dict]:
    return [dict(r) for r in rows]


def _save_upload(file: UploadFile, allowed: set[str]) -> str:
    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in allowed:
        raise HTTPException(status_code=400, detail=f"不支持的文件类型：{suffix or '未知'}")
    name = f"{uuid.uuid4().hex}{suffix}"
    dest = db.UPLOAD_DIR / name
    dest.parent.mkdir(parents=True, exist_ok=True)
    with dest.open("wb") as fh:
        while chunk := file.file.read(1024 * 1024):
            fh.write(chunk)
    return str(dest)


@app.get("/")
def index():
    return FileResponse(str(STATIC_DIR / "index.html"))


# ---- 登录防爆破（进程内轻量限速，无额外依赖） ----
# 公网链接上有人拿 admin 撞库时，连续失败若干次就临时锁定该用户名，挡掉暴力猜密码。
# 纯内存、重启即清空；只按用户名计数（经隧道时来源 IP 都塌缩成 127.0.0.1，按 IP
# 计数会一锁锁住所有人），成功登录即清零。登录接口是单进程事件循环里的无 await
# 同步段，字典操作本身不会被并发打断；仍加锁以免将来改写时踩坑。
_LOGIN_MAX_FAILS = 5              # 连续失败多少次触发锁定
_LOGIN_WINDOW = 15 * 60           # 统计失败的时间窗（秒）
_LOGIN_LOCK = 5 * 60              # 触发后锁定时长（秒）
_login_fails: dict[str, list[float]] = {}     # 用户名 -> 失败时间戳
_login_locked: dict[str, float] = {}          # 用户名 -> 解封时间戳
_login_guard = threading.Lock()


def _login_key(username: str) -> str:
    # 归一化，避免 "Admin"/" admin" 换个写法绕过同一份计数
    return (username or "").strip().lower()


def _login_locked_seconds(username: str) -> int:
    now = time.time()
    with _login_guard:
        until = _login_locked.get(_login_key(username), 0.0)
        return int(until - now) if until > now else 0


def _login_note_failure(username: str) -> None:
    key = _login_key(username)
    now = time.time()
    with _login_guard:
        fails = [t for t in _login_fails.get(key, []) if now - t < _LOGIN_WINDOW]
        fails.append(now)
        if len(fails) >= _LOGIN_MAX_FAILS:
            _login_locked[key] = now + _LOGIN_LOCK
            _login_fails[key] = []          # 锁定后重新计数
        else:
            _login_fails[key] = fails
        # 顺手清理长期无失败记录的用户名，避免被随机用户名撑大字典
        if len(_login_fails) > 1000:
            for k in [k for k, v in _login_fails.items()
                      if not v or now - v[-1] > _LOGIN_WINDOW]:
                _login_fails.pop(k, None)


def _login_note_success(username: str) -> None:
    key = _login_key(username)
    with _login_guard:
        _login_fails.pop(key, None)
        _login_locked.pop(key, None)


@app.post("/api/login")
async def login(payload: dict):
    username = str(payload.get("username", ""))
    password = str(payload.get("password", ""))
    locked = _login_locked_seconds(username)
    if locked > 0:
        mins, secs = divmod(locked, 60)
        human = f"{mins} 分 {secs} 秒" if mins else f"{secs} 秒"
        raise HTTPException(
            status_code=429,
            detail=f"登录失败次数过多，已临时锁定，请 {human}后再试",
            headers={"Retry-After": str(locked)},
        )
    user = auth.verify_login(username, password)
    if not user:
        _login_note_failure(username)
        raise HTTPException(status_code=401, detail="用户名或密码不正确")
    _login_note_success(username)
    token = auth.create_session(user["username"])
    db.audit(user["username"], "登录", user["username"])
    resp = JSONResponse({"username": user["username"], "display_name": user["display_name"],
                         "role": user["role"]})
    resp.set_cookie(auth.COOKIE_NAME, token, httponly=True, samesite="lax",
                    max_age=86400 * auth.SESSION_DAYS)
    return resp


@app.post("/api/logout")
def logout(request: Request):
    token = request.cookies.get(auth.COOKIE_NAME)
    if token:
        auth.drop_session(token)
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(auth.COOKIE_NAME)
    return resp


@app.get("/api/me")
def me(user=Depends(user_dep)):
    solo = _solo()
    return {"username": user["username"], "display_name": user["display_name"],
            "role": user["role"],
            "role_label": "本机模式" if solo else auth.ROLES.get(user["role"], user["role"]),
            "solo": solo}


def _env_info() -> dict:
    """前端要展示「在本机终端跑这条命令」时用到的路径信息。

    `sau` 只装在项目 .venv 里、没进 PATH，直接给 `sau bilibili login` 会让人
    在终端里撞「无法将"sau"项识别为 cmdlet」，所以这里把仓库根目录和带路径的
    可执行文件一起下发，前端拼成两行可直接粘贴的命令。
    """
    root = db.ROOT_DIR
    if sys.platform == "win32":
        rel = "." + chr(92) + ".venv" + chr(92) + "Scripts" + chr(92) + "sau.exe"
        exe = root / ".venv" / "Scripts" / "sau.exe"
    else:
        rel = "./.venv/bin/sau"
        exe = root / ".venv" / "bin" / "sau"
    return {
        "repo_root": str(root),
        "sau_rel": rel,
        "sau_exe": str(exe),
        "sau_exists": exe.exists(),
    }


@app.get("/api/meta")
def meta(user=Depends(user_dep)):
    accounts = account_state.enrich(db.query(
        "SELECT * FROM accounts WHERE enabled = 1 ORDER BY platform, alias"))
    info = {p: {**v, "title_min": failure.TITLE_MIN.get(p, 1)} for p, v in PLATFORM_INFO.items()}
    return {
        "platforms": PLATFORMS,
        "platform_info": info,
        "accounts": accounts,
        "roles": auth.ROLES,
        "permissions": {
            # 个人使用：任何登录用户都能发布、重试、填验证码、扫码登录
            "operate": True,
            "manage": user["role"] == "admin",
        },
        "settings": get_settings(user),
        "env": _env_info(),
    }


@app.get("/api/accounts")
def list_accounts(user=Depends(user_dep)):
    """账号列表自带登录态识别结果，前端不用再逐个点检查。"""
    return account_state.enrich(db.query("SELECT * FROM accounts ORDER BY platform, alias"))


@app.get("/api/accounts/summary")
def accounts_summary(user=Depends(user_dep)):
    """按平台汇总登录态，账号页顶部总览与提交页提示都用它。"""
    accounts = account_state.enrich(db.query("SELECT * FROM accounts ORDER BY platform, alias"))
    return account_state.summary(accounts)


@app.post("/api/accounts")
async def add_account(payload: dict, user=Depends(user_dep)):
    auth.require(user, "submitter")
    platform = str(payload.get("platform", ""))
    if platform not in PLATFORMS:
        raise HTTPException(status_code=400, detail="不支持的平台")
    # 账号只有一个标识符＝自增 id：先占位插入拿到 id，再把 id 写进 alias 作为本地登录文件名。
    # 显示名默认「平台 #id」，之后可随时「重命名」；重命名不影响登录文件。
    tmp_alias = "tmp_" + uuid.uuid4().hex[:12]
    rowid = db.execute(
        "INSERT INTO accounts (platform, alias, display_name, note) VALUES (?,?,?,?)",
        (platform, tmp_alias, "", str(payload.get("note", "")).strip()),
    )
    alias = str(rowid)
    display_name = f"{PLATFORMS.get(platform, platform)} #{rowid}"
    db.execute("UPDATE accounts SET alias=?, display_name=? WHERE id=?", (alias, display_name, rowid))
    db.audit(user["username"], "新增账号", f"{platform}/{alias}")
    return {"ok": True, "id": rowid, "display_name": display_name,
            "login_command": publisher.login_hint(platform, alias)}


@app.post("/api/accounts/{account_id}/rename")
def rename_account(account_id: int, payload: dict, user=Depends(user_dep)):
    """只改显示名，不动别名——别名决定本地登录文件名，改名不能让登录态失效。"""
    auth.require(user, "admin")
    row = db.one("SELECT * FROM accounts WHERE id = ?", (account_id,))
    if not row:
        raise HTTPException(status_code=404, detail="账号不存在")
    name = str(payload.get("display_name", "")).strip()
    if not name:
        raise HTTPException(status_code=400, detail="显示名不能为空")
    if len(name) > 40:
        raise HTTPException(status_code=400, detail="显示名最长 40 个字符")
    db.execute("UPDATE accounts SET display_name = ? WHERE id = ?", (name, account_id))
    db.audit(user["username"], "重命名账号", f"{row['platform']}/{row['alias']}", name[:200])
    return {"ok": True, "display_name": name}


@app.delete("/api/accounts/{account_id}")
def delete_account(account_id: int, user=Depends(user_dep)):
    """删除平台账号，并清掉本机对应的登录态文件。

    删除前若该账号还有未完成的发布任务，先拦住，避免发布到一半账号被抽走；
    同时中断可能正在进行的扫码登录，防止删完它又把 cookie 写回来。
    """
    auth.require(user, "admin")
    row = db.one("SELECT * FROM accounts WHERE id = ?", (account_id,))
    if not row:
        raise HTTPException(status_code=404, detail="账号不存在")

    busy = db.one(
        "SELECT 1 FROM targets WHERE platform = ? AND account = ? AND status IN ('pending','running')",
        (row["platform"], row["alias"]),
    )
    if busy:
        raise HTTPException(status_code=409, detail="该账号还有未完成的发布任务，请等发布结束后再删除")

    try:
        login_flow.cancel(account_id)
    except Exception:                                      # noqa: BLE001 取消失败不影响删除
        pass

    cookie = account_state.cookie_path(row["platform"], row["alias"])
    try:
        cookie.unlink(missing_ok=True)
    except OSError:
        pass

    db.execute("DELETE FROM accounts WHERE id = ?", (account_id,))
    db.audit(user["username"], "删除账号", f"{row['platform']}/{row['alias']}",
             "已删除账号及本地登录文件")
    return {"ok": True}


@app.post("/api/accounts/{account_id}/login")
def start_login(account_id: int, payload: dict | None = None, user=Depends(user_dep)):
    """在网页上发起扫码登录，二维码直接回传到页面，无需命令行。"""
    auth.require(user, "submitter")
    row = db.one("SELECT * FROM accounts WHERE id = ?", (account_id,))
    if not row:
        raise HTTPException(status_code=404, detail="账号不存在")
    payload = payload or {}
    # 未显式指定时跟随“后台静默”设置：后台模式下不弹窗，等需要人工再自动升级为可见窗口
    if "show_window" in payload:
        show_window = bool(payload["show_window"])
    else:
        show_window = db.get_setting("background_mode") == "0"
    # 幂等挂接：提醒横幅点「去处理」时账号可能已在登录中，直接复用现有会话，不再返回 409
    if payload.get("attach") and login_flow.get_state(account_id).get("status") in ("running", "waiting"):
        return {"ok": True, "attached": True}
    result = login_flow.start(row, show_window=show_window)
    if not result.get("ok"):
        raise HTTPException(status_code=409, detail=result.get("message", "启动失败"))
    db.audit(user["username"], "发起扫码登录", f"{row['platform']}/{row['alias']}")
    return {"ok": True}


@app.get("/api/accounts/{account_id}/login-state")
def login_state(account_id: int, user=Depends(user_dep)):
    return login_flow.get_state(account_id)


@app.post("/api/accounts/{account_id}/login/cancel")
def cancel_login(account_id: int, user=Depends(user_dep)):
    """中断正在进行的扫码登录。

    典型场景：扫完才发现这个微信号还没开通视频号、或者二维码已经过期，
    之前只能干等 5 分钟超时，期间再点「扫码登录」会被 409 挡住。
    """
    auth.require(user, "submitter")
    row = db.one("SELECT * FROM accounts WHERE id = ?", (account_id,))
    if not row:
        raise HTTPException(status_code=404, detail="账号不存在")
    result = login_flow.cancel(account_id)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("message", "取消失败"))
    db.audit(user["username"], "取消扫码登录", f"{row['platform']}/{row['alias']}")
    return result


@app.get("/api/tasks")
def list_tasks(status: str = "", user=Depends(user_dep)):
    sql = ("SELECT t.*, (SELECT COUNT(*) FROM targets g WHERE g.task_id = t.id) AS target_count,"
           " (SELECT COUNT(*) FROM targets g WHERE g.task_id = t.id AND g.status='success') AS success_count"
           " FROM tasks t")
    params: tuple = ()
    where = []
    if status:
        where.append("t.status = ?")
        params += (status,)
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY t.id DESC LIMIT 200"
    return _rows(db.query(sql, params))


@app.get("/api/attention")
def attention(user=Depends(user_dep)):
    """全局提醒：需要验证码的发布、以及需要扫码/二次验证的登录。前端据此显示横幅。"""
    pubs = db.query(
        "SELECT tg.id AS target_id, tg.task_id, tg.platform, tg.account,"
        "       tk.title AS task_title, a.display_name AS account_name"
        " FROM targets tg JOIN tasks tk ON tk.id = tg.task_id"
        " LEFT JOIN accounts a ON a.platform = tg.platform AND a.alias = tg.account"
        " WHERE tg.status = 'running' AND tg.needs_code = 1 ORDER BY tg.id")
    return {"publish": [dict(r) for r in pubs], "login": login_flow.all_states()}


@app.get("/api/tasks/{task_id}")
def get_task(task_id: int, user=Depends(user_dep)):
    task = db.one("SELECT * FROM tasks WHERE id = ?", (task_id,))
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    targets = [dict(r) for r in
               db.query("SELECT * FROM targets WHERE task_id = ? ORDER BY id", (task_id,))]

    # 失败归因：按落库的 error_kind 决定提示什么。旧数据没有 error_kind，
    # 就现场按错误文本归类一次，避免把本地校验错误也归到登录态上。
    accounts = {f"{r['platform']}/{r['alias']}": r
                for r in db.query("SELECT * FROM accounts")}
    for target in targets:
        acct = accounts.get(f"{target['platform']}/{target['account']}")
        if not acct:
            continue
        login = account_state.describe(target["platform"], target["account"])
        target["login"] = login
        target["title_min"] = failure.TITLE_MIN.get(target["platform"], 1)
        target["title_limit"] = PLATFORM_INFO.get(target["platform"], {}).get("title_limit")
        if target["status"] != "failed":
            continue
        if (target["error"] or "").strip() == "已取消发布":
            target["error_kind"] = "cancelled"
            target["failure_label"] = "已取消"
            target["failure_hint"] = "这条是你手动取消的，不是平台报错。需要的话可以改文案重发。"
            target["can_edit_retry"] = True
            continue
        kind = target.get("error_kind") or failure.classify(
            target["platform"], target["error"] or "")["kind"]
        target["error_kind"] = kind
        target["failure_label"], target["failure_hint"] = _failure_text(
            kind, login, target["error"] or "")
        # 只有标题/文案类校验失败才给「改文案重发」；封面、权限、超时等问题改文案没用
        target["can_edit_retry"] = failure.copy_editable(
            kind, target["error"] or "")

    # 排队中的目标：告诉用户「为什么还没开始」。刚失败过的账号会被冷却拦住，
    # 以前只显示「排队中」，点了重试看到没动静会以为按钮坏了。
    for target in targets:
        target["cooldown_until"] = None
        if target["status"] == "pending" and not target.get("retry_now"):
            target["cooldown_until"] = publisher.cooldown_until(
                target["platform"], target["account"])

    data = dict(task)
    data["targets"] = targets
    return data


# 失败类型 → 面向用户的一句话。只有 login 才提重新扫码。
def _failure_text(kind: str, login: dict, error: str = "") -> tuple[str, str]:
    if kind == "login":
        if login["state"] == "ok":
            return ("登录/授权被平台拒绝",
                    f"平台明确返回了登录或授权错误，但本地凭证看起来仍有效（{login['state_label']}）。"
                    "常见原因：发布权限未开通、需实名、账号被风控、或同一账号在别处重新登录把会话顶掉了。"
                    "先到账号页重新扫码，再核对平台后台能否手动发布。")
        return ("登录已失效", login["hint"])
    if kind == "validation":
        reason = failure.pick_cause(error, 160)
        if "封面" in reason:
            return ("缺封面（已支持自动截取）",
                    "微博后台把封面设为必填。现在重发时会自动用视频首帧截一张 16:9 封面顶上，"
                    "直接点「改文案重发」即可；想要特定封面就在提交页单独上传一张。")
        tail = "改好文案后点「改文案重发」即可，视频不用重新上传。"
        return ("内容不符合平台要求", f"{reason}。{tail}" if reason else tail)
    if kind == "risk":
        return ("被平台风控拦截", "已自动停止，避免加重处罚。建议隔几小时、换网络环境再发，并核对账号是否有违规通知。")
    if kind == "upload":
        return ("上传阶段卡住", "视频一直在上传但没完成，通常是页面被弹回首页或网络中断。重试一次通常就能过。")
    if kind == "sms":
        return ("等验证码超时", "平台要求短信验证码，超时没提交。重试后在任务详情页把验证码填进去。")
    if kind == "timeout":
        return ("执行超时", "浏览器卡住超过上限。重试，或临时切到可见窗口运行观察卡在哪一步。")
    if kind == "transcode":
        return ("视频预处理失败", "源文件读不出来或转码失败，换一个视频文件再试。")
    return ("失败", "按下方报错定位；重试一次仍不行再查完整日志。")


@app.post("/api/tasks")
async def create_task(
    video: UploadFile = File(...),
    cover: UploadFile | None = File(None),
    payload: str = Form(...),
    user=Depends(user_dep),
):
    try:
        data = json.loads(payload)
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="表单数据格式错误")

    title = str(data.get("title", "")).strip()
    if not title:
        raise HTTPException(status_code=400, detail="请填写任务名称")
    # 统一正文：各平台正文留空时回退到这段，前端已回退一次，这里再兜底
    shared_body = str(data.get("body", "")).strip()
    specs = data.get("targets") or []
    if not specs:
        raise HTTPException(status_code=400, detail="请至少选择一个发布平台")

    # 别名只在同一平台内唯一（cookie 文件名是 <platform>_<alias>.json），
    # 不同平台可以有同名别名（例如抖音和视频号都叫 hqj）。所以必须按
    # (platform, alias) 建索引，只按 alias 会让同名账号互相覆盖、匹配错平台。
    known = {(r["platform"], r["alias"]): r
             for r in db.query("SELECT * FROM accounts WHERE enabled = 1")}
    clean = []
    for spec in specs:
        platform = str(spec.get("platform", ""))
        alias = str(spec.get("account", ""))
        if platform not in PLATFORMS:
            raise HTTPException(status_code=400, detail=f"不支持的平台：{platform}")
        acct = known.get((platform, alias))
        if not acct:
            raise HTTPException(status_code=400, detail=f"账号不存在或已停用：{platform}/{alias}")

        # 提交前先做本地登录态识别：连 cookie 文件都没有的账号，发出去必然失败，
        # 直接拦住并把"该去哪登录"写清楚，比让任务跑完再报错省事
        login = account_state.describe(platform, alias)
        if login["state"] in ("missing", "broken"):
            raise HTTPException(
                status_code=400,
                detail=f"{PLATFORMS[platform]}账号 {alias} 还不能发布：{login['hint']}",
            )
        target_title = str(spec.get("title", "")).strip() or title
        # 标题留空就回退成任务名称，于是「任务名很长」会原样变成平台标题被截断。
        # 提交时就按各平台上限拦住，别等发出去才发现少了半句。
        limit = PLATFORM_INFO.get(platform, {}).get("title_limit")
        if limit and len(target_title) > int(limit):
            raise HTTPException(
                status_code=400,
                detail=f"{PLATFORMS[platform]} 标题最多 {limit} 字，当前 {len(target_title)} 字"
                       f"（标题留空时直接用任务名称）。请在该平台卡片里单独填一个更短的标题",
            )
        target_desc = str(spec.get("desc", "")).strip() or shared_body
        schedule = str(spec.get("schedule", "")).strip() or None
        if schedule and not SCHEDULE_RE.match(schedule):
            raise HTTPException(status_code=400, detail=f"{PLATFORMS[platform]} 的定时时间需为 YYYY-MM-DD HH:MM")
        # 微博的 CLI 没有 --schedule，传过去会 unrecognized arguments 直接失败，
        # 所以在这里就拦住并说清楚，而不是等浏览器白跑一圈才报错。
        if schedule and platform not in publisher.SCHEDULE_PLATFORMS:
            raise HTTPException(
                status_code=400,
                detail=f"{PLATFORMS[platform]} 不支持定时发布，请清空该平台的定时时间"
                       f"（支持定时的有：抖音、视频号、快手、小红书、B站、今日头条）",
            )
        tags = ",".join(t.strip().lstrip("#") for t in str(spec.get("tags", "")).replace("，", ",").split(",") if t.strip())

        # B 站投稿必须带分区 id，缺了上游会直接报错，这里提前拦住
        tid = None
        if platform == "bilibili":
            raw_tid = spec.get("tid")
            try:
                tid = int(raw_tid)
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail="B站发布必须选择分区（tid 为数字）")
            if tid <= 0:
                raise HTTPException(status_code=400, detail="B站分区 id 必须为正整数")

        clean.append((platform, alias, target_title, target_desc, tags,
                      schedule, str(spec.get("short_title", "")).strip() or None,
                      str(spec.get("category", "")).strip() or None, tid,
                      1 if spec.get("as_draft") else 0))

    video_path = _save_upload(video, VIDEO_EXTS)
    cover_path = _save_upload(cover, IMAGE_EXTS) if cover and cover.filename else None

    task_id = db.execute(
        "INSERT INTO tasks (title, video_path, cover_path, created_by, status, note, created_at)"
        " VALUES (?,?,?,?,?,?,?)",
        (title, video_path, cover_path, user["username"], "queued",
         str(data.get("note", "")).strip(), db.now()),
    )
    for row in clean:
        db.execute(
            "INSERT INTO targets (task_id, platform, account, title, description, tags,"
            " schedule, short_title, category, tid, as_draft) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (task_id, *row),
        )
    db.audit(user["username"], "提交任务", f"任务#{task_id}", title)
    return {"ok": True, "task_id": task_id}


def _drop_unsupported_schedule(task_id: int) -> None:
    """历史任务里给微博填过定时时间的，重发前把定时清掉。

    这两个平台的 CLI 没有 --schedule，不清就会一路 unrecognized arguments 失败；
    以前每次重试都白跑一遍浏览器，把它们改成「立即发布」反而能发出去。
    """
    marks = ",".join("?" * len(publisher.SCHEDULE_PLATFORMS))
    db.execute(
        f"UPDATE targets SET schedule=NULL WHERE task_id=? AND schedule IS NOT NULL"
        f" AND platform NOT IN ({marks})",
        (task_id, *sorted(publisher.SCHEDULE_PLATFORMS)),
    )


@app.post("/api/tasks/{task_id}/retry")
def retry(task_id: int, user=Depends(user_dep)):
    """整单重试：把失败的目标重新排队。"""
    auth.require(user, "submitter")
    task = db.one("SELECT * FROM tasks WHERE id = ?", (task_id,))
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    if task["status"] not in ("failed", "partial", "done"):
        raise HTTPException(status_code=400, detail="只有失败或已完成的任务可以重试")
    # 账号已被删除或停用的失败项不再重排回 pending：否则会变成「永远等不到的待发」——
    # 领取时会校验账号存在且启用，它发不出去，却让任务永远卡在 running。改为直接失败并写明原因。
    db.execute(
        "UPDATE targets SET status='failed', error=?"
        " WHERE task_id=? AND status='failed'"
        "   AND NOT EXISTS (SELECT 1 FROM accounts a"
        "       WHERE a.platform=targets.platform AND a.alias=targets.account AND a.enabled=1)",
        ("账号已删除或停用，已跳过重试；请先在账号页重新添加/启用该平台账号。", task_id),
    )
    db.execute(
        "UPDATE targets SET status='pending', error='', output='', finished_at=NULL, needs_code=0"
        " WHERE task_id=? AND status='failed'"
        "   AND EXISTS (SELECT 1 FROM accounts a"
        "       WHERE a.platform=targets.platform AND a.alias=targets.account AND a.enabled=1)",
        (task_id,),
    )
    _drop_unsupported_schedule(task_id)
    db.execute("UPDATE tasks SET status='queued' WHERE id=?", (task_id,))
    # 若重排后没有任何待发目标（全被跳过或本就已成功），立即结算任务状态，
    # 避免任务停在 running/queued 等一个永远不会来的发布。
    publisher._refresh_task(task_id)
    db.audit(user["username"], "重试任务", f"任务#{task_id}")
    return {"ok": True}


@app.post("/api/tasks/{task_id}/targets/{target_id}/retry")
def retry_target(task_id: int, target_id: int, payload: dict | None = None,
                 user=Depends(user_dep)):
    """改文案后单条重发：只重排这一个平台，不动同任务里已成功的其他平台。

    失败后最省事的路是「标题改两个字再发一次」，而不是整单重提重新上传视频。
    """
    auth.require(user, "submitter")
    row = db.one("SELECT * FROM targets WHERE id = ? AND task_id = ?", (target_id, task_id))
    if not row:
        raise HTTPException(status_code=404, detail="发布项不存在")
    if row["status"] == "running":
        raise HTTPException(status_code=409, detail="这一项正在发布中，等它结束再操作")

    payload = payload or {}
    title = str(payload.get("title", row["title"]) or "").strip()
    description = str(payload.get("description", row["description"]) or "")
    tags = str(payload.get("tags", row["tags"]) or "").strip()

    platform = row["platform"]
    info = PLATFORM_INFO.get(platform, {})
    problem = failure.title_problem(platform, title, info.get("title_limit"))
    if problem:
        raise HTTPException(status_code=400, detail=f"{problem}，请改好再重发")

    acct = db.one("SELECT * FROM accounts WHERE platform = ? AND alias = ? AND enabled = 1",
                  (platform, row["account"]))
    if not acct:
        raise HTTPException(status_code=400, detail="该账号已删除或停用，请先在账号页恢复")

    db.execute(
        "UPDATE targets SET title=?, description=?, tags=?, status='pending', error='',"
        " error_kind='', output='', needs_code=0, finished_at=NULL, started_at=NULL,"
        " retry_now=1 WHERE id=?",
        (title, description, tags, target_id),
    )
    _drop_unsupported_schedule(task_id)
    db.execute("UPDATE tasks SET status='queued' WHERE id=?", (task_id,))
    publisher._refresh_task(task_id)
    db.audit(user["username"], "改文案重发", f"任务#{task_id}",
             f"{PLATFORM_INFO.get(platform, {}).get('label', platform)}/{row['account']}："
             f"标题「{title}」")
    return {"ok": True, "title": title}


@app.post("/api/tasks/{task_id}/cancel")
def cancel(task_id: int, user=Depends(user_dep)):
    """取消发布：排队的直接标为已取消，执行中的结束其浏览器子进程。"""
    auth.require(user, "submitter")
    task = db.one("SELECT * FROM tasks WHERE id = ?", (task_id,))
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")

    pending = db.query(
        "SELECT id FROM targets WHERE task_id = ? AND status = 'pending'", (task_id,))

    # 排队中的不可能再发出：直接结算为失败（已取消）。
    db.execute(
        "UPDATE targets SET status='failed', error=?, finished_at=? WHERE task_id=? AND status='pending'",
        ("已取消发布", db.now(), task_id),
    )
    # 先结算排队、再抓执行中的，缩小「刚好被 worker 领走」的竞态窗口。
    # 执行中的：标记取消并尽力结束其子进程树，worker 收尾时会写成「已取消发布」。
    running = db.query(
        "SELECT id FROM targets WHERE task_id = ? AND status = 'running'", (task_id,))
    for row in running:
        publisher.cancel_target(row["id"])

    publisher._refresh_task(task_id)
    db.audit(user["username"], "取消发布", f"任务#{task_id}",
             f"取消排队 {len(pending)} 项，中断执行中 {len(running)} 项")
    return {"ok": True, "cancelled_pending": len(pending),
            "cancelling_running": len(running)}


@app.post("/api/tasks/{task_id}/verify-code")
def submit_verify_code(task_id: int, payload: dict, user=Depends(user_dep)):
    """把短信验证码交给正在运行的上传进程。

    抖音在首次发布或风控触发时会要求短信验证，上游脚本读不到验证码就会
    无限重试，所以这里必须提供一个页面入口。
    """
    auth.require(user, "submitter")
    code = str(payload.get("code", "")).strip()
    if not re.fullmatch(r"\d{4,8}", code):
        raise HTTPException(status_code=400, detail="验证码应为 4–8 位数字")

    row = db.one(
        "SELECT * FROM targets WHERE task_id = ? AND status = 'running' ORDER BY id LIMIT 1",
        (task_id,),
    )
    if not row:
        raise HTTPException(status_code=409, detail="该任务当前没有在执行，无法填写验证码")

    # 允许提前提交：弹窗还没出现时先写入，上游一旦要求就能立刻用上。
    # 并行发布时同一任务可能有多个平台同时在跑，各自读自己的验证码文件，所以广播给它们。
    platforms = [r["platform"] for r in db.query(
        "SELECT DISTINCT platform FROM targets WHERE task_id = ?", (task_id,))]
    if not platforms:
        platforms = [row["platform"]]
    for p in platforms:
        publisher.write_verify_code(code, p)
    # 验证码已交到上游手里，熄灭提醒；上游若还要下一轮验证会再次置位。
    db.execute("UPDATE targets SET needs_code=0 WHERE task_id=? AND status='running'", (task_id,))
    db.audit(user["username"], "提交验证码", f"任务#{task_id}",
             f"{row['platform']}/{row['account']} 已提交 {len(code)} 位验证码"
             + ("" if row["needs_code"] else "（提前提交，等待平台要求）"))
    return {"ok": True, "waiting": bool(row["needs_code"])}


@app.get("/api/settings")
def get_settings(user=Depends(user_dep)):
    return {
        "background_mode": db.get_setting("background_mode") != "0",
        "sms_wait_seconds": int(db.get_setting("sms_wait_seconds") or 240),
        "upload_wait_seconds": int(db.get_setting("upload_wait_seconds") or 300),
        "account_cooldown_minutes": int(db.get_setting("account_cooldown_minutes") or 15),
    }


@app.post("/api/settings")
def update_settings(payload: dict, user=Depends(user_dep)):
    auth.require(user, "admin")
    if "background_mode" in payload:
        db.set_setting("background_mode", "1" if payload["background_mode"] else "0")
    elif "headed" in payload:  # 兼容旧前端：headed = 非后台
        db.set_setting("background_mode", "0" if payload["headed"] else "1")
    for key, label in (("sms_wait_seconds", "验证码等待"), ("upload_wait_seconds", "上传等待")):
        if key in payload:
            try:
                seconds = int(payload[key])
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail=f"{label}秒数必须是整数")
            db.set_setting(key, str(max(30, min(1800, seconds))))
    if "account_cooldown_minutes" in payload:
        try:
            mins = int(payload["account_cooldown_minutes"])
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="账号冷却分钟数必须是整数")
        db.set_setting("account_cooldown_minutes", str(max(0, min(1440, mins))))
    db.audit(user["username"], "修改设置", "发布设置", json.dumps(payload, ensure_ascii=False)[:200])
    return get_settings(user)


@app.get("/api/audit")
def audit_log(user=Depends(user_dep), limit: int = 200):
    auth.require(user, "submitter")
    return _rows(db.query("SELECT * FROM audit ORDER BY id DESC LIMIT ?", (min(limit, 500),)))
