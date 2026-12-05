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

from . import account_state, auth, db, login_flow, publisher

STATIC_DIR = Path(__file__).resolve().parent / "static"
VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".avi", ".mkv", ".flv", ".webm"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}
PLATFORMS = {
    "douyin": "抖音",
    "tencent": "视频号",
    "kuaishou": "快手",
    "xiaohongshu": "小红书",
    "bilibili": "B站",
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
}
SCHEDULE_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$")


def _solo() -> bool:
    """个人单机版（免密）模式：本地打开即用，不需要账号密码。"""
    return os.environ.get("SAU_SOLO") == "1"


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
    resp.set_cookie(auth.COOKIE_NAME, token, httponly=True, samesite="lax", max_age=86400 * 7)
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
    return {
        "platforms": PLATFORMS,
        "platform_info": PLATFORM_INFO,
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


def _unique_alias(platform: str, display_name: str) -> str:
    """按显示名生成该平台下唯一的英文别名。

    别名只在本地会话文件 cookies/<platform>_<alias>.json 与命令行里用，
    不再让使用者填写、也不在界面上展示；由显示名派生，冲突时加序号。
    """
    base = re.sub(r"[^a-z0-9]+", "_", (display_name or "").lower()).strip("_")[:30] or "acc"
    candidate, i = base, 2
    while db.one("SELECT id FROM accounts WHERE platform=? AND alias=?", (platform, candidate)):
        candidate = f"{base}_{i}"[:40]
        i += 1
    return candidate


@app.post("/api/accounts")
async def add_account(payload: dict, user=Depends(user_dep)):
    auth.require(user, "submitter")
    platform = str(payload.get("platform", ""))
    if platform not in PLATFORMS:
        raise HTTPException(status_code=400, detail="不支持的平台")
    display_name = str(payload.get("display_name", "")).strip()
    alias = str(payload.get("alias", "")).strip() or _unique_alias(platform, display_name)
    if not re.fullmatch(r"[A-Za-z0-9_\-]{1,40}", alias):
        raise HTTPException(status_code=400, detail="生成的账号标识不合法，请换个显示名")
    if db.one("SELECT id FROM accounts WHERE platform=? AND alias=?", (platform, alias)):
        raise HTTPException(status_code=400, detail="该平台下已存在同名账号")
    db.execute(
        "INSERT INTO accounts (platform, alias, display_name, owner, note) VALUES (?,?,?,?,?)",
        (platform, alias, display_name,
         str(payload.get("owner", "")).strip(), str(payload.get("note", ""))),
    )
    db.audit(user["username"], "新增账号", f"{platform}/{alias}")
    return {"ok": True, "login_command": publisher.login_hint(platform, alias)}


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
    show_window = bool((payload or {}).get("show_window", True))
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


# 正在手动在线校验的账号 id，防止同一账号被重复点、并发启动多个浏览器
_CHECKING: set[int] = set()
_CHECKING_LOCK = threading.Lock()

# 「在线校验全部」的后台任务进度；同一时刻只跑一轮，前端轮询这个状态
_CHECK_ALL_STATE: dict = {
    "running": False, "done": False, "total": 0, "finished": 0,
    "message": "", "started": 0.0,
}
_CHECK_ALL_LOCK = threading.Lock()


@app.post("/api/accounts/{account_id}/check")
def check_account_now(account_id: int, user=Depends(user_dep)):
    """手动触发一次在线登录态校验。

    平时识别只读本地 cookie 文件；点这个按钮才真启动一次无头浏览器到平台确认。
    校验结果写回账号表并记审计。用后台线程跑，HTTP 立即返回，前端轮询刷新。
    """
    auth.require(user, "submitter")
    row = db.one("SELECT * FROM accounts WHERE id = ?", (account_id,))
    if not row:
        raise HTTPException(status_code=404, detail="账号不存在")
    platform, alias = row["platform"], row["alias"]
    if not account_state.cookie_path(platform, alias).exists():
        raise HTTPException(status_code=400, detail="本机还没有该账号的登录文件，请先登录")
    with _CHECKING_LOCK:
        if account_id in _CHECKING:
            raise HTTPException(status_code=409, detail="该账号正在校验中，请稍候")
        _CHECKING.add(account_id)

    def worker() -> None:
        try:
            ok, detail = publisher.check_account(platform, alias)
            db.execute(
                "UPDATE accounts SET last_check_at=?, last_check_ok=? WHERE id=?",
                (db.now(), 1 if ok else 0, account_id),
            )
            label = publisher.PLATFORM_LABEL.get(platform, platform)
            db.audit("system", "在线校验登录态", f"{label}/{alias}",
                     "有效" if ok else (detail or "无效")[:300])
        except Exception:                                  # noqa: BLE001 校验线程不能拖垮服务
            pass
        finally:
            with _CHECKING_LOCK:
                _CHECKING.discard(account_id)

    threading.Thread(target=worker, name=f"check-{account_id}", daemon=True).start()
    db.audit(user["username"], "触发在线校验", f"{platform}/{alias}")
    return {"ok": True}


@app.post("/api/accounts/check-all")
def check_all_now(user=Depends(user_dep)):
    """对所有已有登录文件的账号逐个做一次在线校验。

    和单个「在线校验」是同一种真校验（起无头浏览器 / biliup renew），只是
    串行跑一遍全部账号。放后台线程里跑、HTTP 立即返回，前端轮询进度；
    同一时刻只允许一轮，避免并发起来一堆浏览器。
    """
    auth.require(user, "submitter")
    with _CHECK_ALL_LOCK:
        if _CHECK_ALL_STATE["running"]:
            return {"ok": True, "already": True}
        _CHECK_ALL_STATE.update(running=True, done=False, total=0, finished=0,
                                message="准备校验…", started=time.time())

    def worker() -> None:
        try:
            rows = db.query("SELECT * FROM accounts WHERE enabled = 1 ORDER BY platform, id")
            todo = [r for r in rows
                    if account_state.cookie_path(r["platform"], r["alias"]).exists()]
            with _CHECK_ALL_LOCK:
                _CHECK_ALL_STATE["total"] = len(todo)
            finished = 0
            for row in todo:
                if publisher._has_pending_publish():
                    with _CHECK_ALL_LOCK:
                        _CHECK_ALL_STATE["message"] = "有发布任务在排队，已暂停校验"
                    break
                platform, alias = row["platform"], row["alias"]
                label = publisher.PLATFORM_LABEL.get(platform, platform)
                with _CHECK_ALL_LOCK:
                    _CHECK_ALL_STATE["message"] = (
                        f"正在校验 {label}/{row['display_name'] or alias}…")
                ok, detail = publisher.check_account(platform, alias)
                db.execute(
                    "UPDATE accounts SET last_check_at=?, last_check_ok=? WHERE id=?",
                    (db.now(), 1 if ok else 0, row["id"]),
                )
                db.audit("system", "在线校验全部", f"{label}/{alias}",
                         "有效" if ok else (detail or "无效")[:300])
                finished += 1
                with _CHECK_ALL_LOCK:
                    _CHECK_ALL_STATE["finished"] = finished
            with _CHECK_ALL_LOCK:
                _CHECK_ALL_STATE["running"] = False
                _CHECK_ALL_STATE["done"] = True
                if not _CHECK_ALL_STATE["message"].startswith("有发布任务"):
                    _CHECK_ALL_STATE["message"] = f"已完成，共校验 {finished} 个账号"
        except Exception as exc:                       # noqa: BLE001 校验线程不能拖垮服务
            with _CHECK_ALL_LOCK:
                _CHECK_ALL_STATE.update(running=False, done=True,
                                        message=f"校验异常：{exc}")

    threading.Thread(target=worker, name="check-all", daemon=True).start()
    db.audit(user["username"], "在线校验全部", "全部账号", "已发起")
    return {"ok": True, "already": False}


@app.get("/api/accounts/check-all-state")
def check_all_state(user=Depends(user_dep)):
    with _CHECK_ALL_LOCK:
        return dict(_CHECK_ALL_STATE)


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


@app.get("/api/tasks/{task_id}")
def get_task(task_id: int, user=Depends(user_dep)):
    task = db.one("SELECT * FROM tasks WHERE id = ?", (task_id,))
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    targets = [dict(r) for r in
               db.query("SELECT * FROM targets WHERE task_id = ? ORDER BY id", (task_id,))]

    # 发布失败时顺手给出该账号当前的登录态，页面就能直接提示"去重新登录"，
    # 而不是让人对着一串 cookie 报错猜
    accounts = {f"{r['platform']}/{r['alias']}": r
                for r in db.query("SELECT * FROM accounts")}
    login_words = ("cookie", "登录", "login", "未授权", "失效", "invalid", "expired")
    for target in targets:
        acct = accounts.get(f"{target['platform']}/{target['account']}")
        if not acct:
            continue
        login = account_state.describe(target["platform"], target["account"],
                                       acct["last_check_ok"], acct["last_check_at"])
        target["login"] = login
        if target["status"] == "failed" and any(
                w in (target["error"] or "").lower() for w in login_words):
            if login["state"] in ("ok", "unverified"):
                # 本地识别说"有效"，但平台实际报了登录/授权错误 —— 这时候再甩
                # "可以直接发布"就自相矛盾了。给出能落地处理的建议。
                target["failure_hint"] = (
                    f"平台返回了登录/授权相关错误，但本地识别显示「{login['state_label']}」。"
                    "这通常说明账号虽已登录、却无法发布（例如未开通对应发布权限、被风控、需实名等）。"
                    "请到账号页重新扫码登录，并点「在线校验」确认，再到平台后台核对账号能否正常发布。"
                )
            else:
                target["failure_hint"] = login["hint"]

    data = dict(task)
    data["targets"] = targets
    return data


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
        login = account_state.describe(platform, alias,
                                       acct["last_check_ok"], acct["last_check_at"])
        if login["state"] in ("missing", "broken"):
            raise HTTPException(
                status_code=400,
                detail=f"{PLATFORMS[platform]}账号 {alias} 还不能发布：{login['hint']}",
            )
        target_title = str(spec.get("title", "")).strip() or title
        target_desc = str(spec.get("desc", "")).strip() or shared_body
        schedule = str(spec.get("schedule", "")).strip() or None
        if schedule and not SCHEDULE_RE.match(schedule):
            raise HTTPException(status_code=400, detail=f"{PLATFORMS[platform]} 的定时时间需为 YYYY-MM-DD HH:MM")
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


@app.post("/api/tasks/{task_id}/retry")
def retry(task_id: int, user=Depends(user_dep)):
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
        "UPDATE targets SET status='pending', error='', output='', finished_at=NULL"
        " WHERE task_id=? AND status='failed'"
        "   AND EXISTS (SELECT 1 FROM accounts a"
        "       WHERE a.platform=targets.platform AND a.alias=targets.account AND a.enabled=1)",
        (task_id,),
    )
    db.execute("UPDATE tasks SET status='queued' WHERE id=?", (task_id,))
    # 若重排后没有任何待发目标（全被跳过或本就已成功），立即结算任务状态，
    # 避免任务停在 running/queued 等一个永远不会来的发布。
    publisher._refresh_task(task_id)
    db.audit(user["username"], "重试任务", f"任务#{task_id}")
    return {"ok": True}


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
    db.audit(user["username"], "提交验证码", f"任务#{task_id}",
             f"{row['platform']}/{row['account']} 已提交 {len(code)} 位验证码"
             + ("" if row["needs_code"] else "（提前提交，等待平台要求）"))
    return {"ok": True, "waiting": bool(row["needs_code"])}


def _fmt_epoch(raw) -> str | None:
    """epoch 秒转本地时间字符串；0/空返回 None。"""
    try:
        ts = float(raw)
    except (TypeError, ValueError):
        return None
    if ts <= 0:
        return None
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))


@app.get("/api/settings")
def get_settings(user=Depends(user_dep)):
    return {
        "headed": publisher.headed_enabled(),
        "sms_wait_seconds": int(db.get_setting("sms_wait_seconds") or 240),
        "upload_wait_seconds": int(db.get_setting("upload_wait_seconds") or 300),
        "auto_check_enabled": db.get_setting("auto_check_enabled") != "0",
        "auto_check_hours": int(db.get_setting("auto_check_hours") or 24),
        "auto_check_last_run": _fmt_epoch(db.get_setting("auto_check_last_run")),
        "publish_paused": db.get_setting("publish_paused") == "1",
        "account_cooldown_minutes": int(db.get_setting("account_cooldown_minutes") or 15),
    }


@app.post("/api/settings")
def update_settings(payload: dict, user=Depends(user_dep)):
    auth.require(user, "admin")
    if "headed" in payload:
        db.set_setting("headed", "1" if payload["headed"] else "0")
    for key, label in (("sms_wait_seconds", "验证码等待"), ("upload_wait_seconds", "上传等待")):
        if key in payload:
            try:
                seconds = int(payload[key])
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail=f"{label}秒数必须是整数")
            db.set_setting(key, str(max(30, min(1800, seconds))))
    if "auto_check_enabled" in payload:
        db.set_setting("auto_check_enabled", "1" if payload["auto_check_enabled"] else "0")
    if "auto_check_hours" in payload:
        try:
            hours = int(payload["auto_check_hours"])
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="自动检查间隔必须是整数小时")
        db.set_setting("auto_check_hours", str(max(1, min(168, hours))))
    if "publish_paused" in payload:
        db.set_setting("publish_paused", "1" if payload["publish_paused"] else "0")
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
