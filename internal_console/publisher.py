"""串行发布执行器。

设计要点：
1. 全局单 worker 线程 —— 同一时刻只跑一个浏览器任务，避免登录态互相踩踏；
2. 状态机落库，进程重启可恢复，不会出现"卡在运行中"；
3. subprocess 用参数列表调用，不拼 shell，标题里的引号等字符不会造成注入。
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

from . import account_state, db, media

PLATFORM_LABEL = {
    "douyin": "抖音",
    "tencent": "视频号",
    "kuaishou": "快手",
    "xiaohongshu": "小红书",
    "bilibili": "B站",
}

# 各平台封面参数不同：抖音/视频号用 --thumbnail-portrait（3:4 竖版），
# 快手/小红书/B站只有 --thumbnail（比例按各自要求，B 站建议 16:10）
THUMBNAIL_FLAG = {
    "douyin": "--thumbnail-portrait",
    "tencent": "--thumbnail-portrait",
    "kuaishou": "--thumbnail",
    "xiaohongshu": "--thumbnail",
    "bilibili": "--thumbnail",
}

# B 站走 biliup，不是浏览器自动化，CLI 里没有 --headless/--headed，
# 多传这个参数会直接 unrecognized arguments 报错
NO_RUNTIME_FLAGS = {"bilibili"}
TASK_TIMEOUT = 30 * 60          # 单次上传上限，防止浏览器卡死占住队列
CHECK_TIMEOUT = 3 * 60
AUTO_CHECK_TICK = 30            # 自动检查调度线程多久看一次是否到点（秒）
LOG_DIR = db.DATA_DIR / "logs"  # 每次执行的完整输出，卡住时可直接 tail

# 上游约定：把验证码写进仓库根目录的文件，它读到后会填入并删除。
# 并行发布时每个平台各用一个文件，避免抖音/快手互相覆盖或误删验证码。
def verify_code_path(platform: str) -> Path:
    return db.ROOT_DIR / f"verify_code_{platform}.txt"

# 子进程输出里的 ANSI 颜色码，落库前清掉，否则报错信息没法看
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
ANSI_FRAGMENT_RE = re.compile(r"(?<![\w:])\d{1,3}(?:;\d{1,3}){1,4}m")

# 上游出现这两句，说明它在等短信验证码，没有输入就会无限重试
SMS_MARKERS = ("等待验证码输入", "检测到短信验证码弹窗")

# 上传阶段的空转检测：这句会每 2 秒刷一次，直到页面出现「重新上传」
UPLOAD_SPIN_MARKER = "正在努力上传视频"
UPLOAD_DONE_MARKERS = ("视频已经传完啦", "视频发布成功", "cookie 更新完毕")

# 风控/违规信号：子进程输出里一旦出现这些字样，说明平台已经在警告，
# 必须立即杀掉进程，不能让它继续点——继续只会加重处罚（限流甚至封号）。
RISK_MARKERS = (
    "操作过于频繁", "请求过于频繁", "发布过于频繁", "请稍后再试", "稍后再试",
    "账号异常", "账号已被", "内容违规", "涉嫌违规", "违反社区", "已被限制",
    "限制发布", "禁止发布", "封禁", "禁言", "风控",
    "too many requests", "rate limit",
)
_RISK_LOWER = tuple(m.lower() for m in RISK_MARKERS)

# 发布、登录、登录态检查都会启动浏览器。同一平台的登录态是共享的 cookie，
# 并发会互相踩踏，所以按「平台」加锁：同平台串行，不同平台可以并行发布。
_PLATFORM_LOCKS = {name: threading.Lock() for name in PLATFORM_LABEL}
_FALLBACK_LOCK = threading.Lock()
_worker_started = False


def platform_lock(platform: str) -> threading.Lock:
    """取某平台的浏览器锁；未知平台退回一把全局兜底锁。"""
    return _PLATFORM_LOCKS.get(platform, _FALLBACK_LOCK)


def clean_line(line: str) -> str:
    return ANSI_FRAGMENT_RE.sub("", ANSI_RE.sub("", line))


def headed_enabled() -> bool:
    return db.get_setting("headed") != "0"


def write_verify_code(code: str, platform: str) -> None:
    """交给上游的验证码：写文件是它在无终端环境下的唯一入口。"""
    verify_code_path(platform).write_text(code.strip(), encoding="utf-8")


def build_command(target, video_path: str, cover_path: str | None) -> list[str]:
    """把一条发布目标翻译成 sau 命令。

    各平台 CLI 参数并不一致，这里必须逐平台处理，不能一套参数打天下：
    - bilibili 必填 --tid（分区 id），且不接受 --headless/--headed
    - 只有抖音/视频号有 --thumbnail-portrait，其余平台是 --thumbnail
    - 只有视频号有 --short-title / --category / --draft
    """
    platform = target["platform"]
    argv = [
        sys.executable, "-X", "utf8", str(db.ROOT_DIR / "sau_cli.py"),
        platform, "upload-video",
        "--account", target["account"],
        "--file", video_path,
        "--title", target["title"],
        "--desc", target["description"] or "",
        "--tags", target["tags"] or "",
    ]
    if platform not in NO_RUNTIME_FLAGS:
        argv.append("--headed" if headed_enabled() else "--headless")

    if platform == "bilibili":
        tid = target["tid"] if "tid" in target.keys() else None
        if not tid:
            raise ValueError("B站发布必须指定分区（tid），请在提交时选择")
        argv += ["--tid", str(int(tid))]

    if target["schedule"]:
        argv += ["--schedule", target["schedule"]]

    if cover_path and platform in THUMBNAIL_FLAG:
        argv += [THUMBNAIL_FLAG[platform], cover_path]

    if platform == "tencent":
        if target["short_title"]:
            argv += ["--short-title", target["short_title"]]
        if target["category"]:
            argv += ["--category", target["category"]]
        if target["as_draft"]:
            argv.append("--draft")
    return argv


def recover_stale() -> None:
    """启动时清理上次进程被中断留下的运行中状态。"""
    db.execute(
        "UPDATE targets SET status='failed', finished_at=?, error=?"
        " WHERE status='running'",
        (db.now(), "服务重启导致中断，请重试"),
    )
    db.execute(
        "UPDATE tasks SET status='failed' WHERE status='running'"
    )


def _claim_next():
    """取出下一条待执行目标，并立即占位。"""
    # 全局停发开关：置 1 后完全不领新任务，用于出事时立即止损
    if db.get_setting("publish_paused") == "1":
        return None

    # 账号冷却：同一平台+账号上一次尝试结束后 N 分钟内不再开始新的，防止失败后
    # 被反复重试、对同一个号连续猛发（这是触发平台风控的主要原因之一）。
    try:
        cooldown_min = int(db.get_setting("account_cooldown_minutes") or 15)
    except (TypeError, ValueError):
        cooldown_min = 15
    cutoff = (datetime.now() - timedelta(minutes=max(0, cooldown_min))).strftime("%Y-%m-%d %H:%M:%S")

    # 同一平台同时只放一个在跑（登录态是共享 cookie），不同平台可并行，
    # 所以排除已有 running 目标的平台，天然把并发限制在「每平台 1 个」。
    row = db.one(
        "SELECT tg.*, tk.video_path, tk.cover_path, tk.title AS task_title, tk.id AS tk_id"
        " FROM targets tg JOIN tasks tk ON tk.id = tg.task_id"
        " WHERE tg.status = 'pending' AND tk.status IN ('queued', 'approved', 'running')"
        "   AND tg.platform NOT IN (SELECT platform FROM targets WHERE status = 'running')"
        # 账号被停用（enabled=0）或已删除的，一律不领取，避免向被封/限流账号继续发布。
        "   AND EXISTS (SELECT 1 FROM accounts a"
        "       WHERE a.platform = tg.platform AND a.alias = tg.account AND a.enabled = 1)"
        "   AND NOT EXISTS (SELECT 1 FROM targets t2"
        "       WHERE t2.platform = tg.platform AND t2.account = tg.account"
        "         AND t2.finished_at IS NOT NULL AND t2.finished_at > ?)"
        " ORDER BY tg.id LIMIT 1",
        (cutoff,),
    )
    if not row:
        return None
    db.execute(
        "UPDATE targets SET status='running', attempt=attempt+1, started_at=? WHERE id=?",
        (db.now(), row["id"]),
    )
    db.execute("UPDATE tasks SET status='running' WHERE id=?", (row["task_id"],))
    return row


def _refresh_task(task_id: int) -> None:
    """根据子任务结果汇总父任务状态。"""
    rows = db.query("SELECT status FROM targets WHERE task_id = ?", (task_id,))
    statuses = [r["status"] for r in rows]
    if any(s in ("pending", "running") for s in statuses):
        return
    if all(s == "success" for s in statuses):
        final = "done"
    elif all(s == "failed" for s in statuses):
        final = "failed"
    else:
        final = "partial"
    db.execute("UPDATE tasks SET status=? WHERE id=?", (final, task_id))


# 瞬时故障自动重试：这类错误重来一次多半就好（抖音 CSP 拦 blob worker、代理/网络
# 抖动、上传中途被 abort 等）。而我们自己的超时/短信/上传卡死不算瞬时，不重试，
# 否则只会在同一个坑里再耗一遍时间。登录失效类也不重试（换个 cookie 才有用）。
MAX_ATTEMPTS = 2
_TRANSIENT_MARKERS = (
    "creating a worker from 'blob",     # 抖音 CSP 拦 blob Worker
    "content security policy",
    "net::err_",                        # 代理/网络层传输失败(ERR_ABORTED/PROXY_CONNECTION_FAILED 等)
)
_NON_TRANSIENT_MARKERS = (
    "未授权", "登录失效", "cookie 失效", "失效", "invalid", "expired", "验证码",
)


def _is_transient_failure(result: dict) -> bool:
    """判断这次失败是否值得自动重试一次。"""
    if result["timeout"] or result["sms"] or result["upload"] or result.get("risk"):
        return False
    text = ((result.get("output") or "") + "\n" + (result.get("error") or "")).lower()
    if any(m in text for m in _NON_TRANSIENT_MARKERS):
        return False
    return any(m in text for m in _TRANSIENT_MARKERS)


def _kill_tree(proc: subprocess.Popen | None) -> None:
    """结束子进程及其拉起的浏览器孙进程。

    只 proc.kill() 只杀掉直接子进程（python），它再拉起的 Chromium 会残留下来，
    长时间运行越攒越多、占内存甚至抢占 cookie。Windows 用 taskkill /T 连整棵进程树
    一起结束；其它平台退回普通 kill。
    """
    if proc is None or proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True, timeout=15,
            )
        except Exception:                  # noqa: BLE001 杀进程失败也别让线程崩
            pass
    try:
        if proc.poll() is None:
            proc.kill()
    except Exception:                      # noqa: BLE001
        pass


def _execute_once(argv, log_path: Path, vcode: Path, target_id: int,
                  sms_wait: int, upload_wait: int) -> dict:
    """跑一次发布子进程，返回结果字典：

    {ok, output, returncode, timeout, sms, upload, error}
    timeout/sms/upload 表示「被看门狗主动中断」的原因。
    """
    chunks: list[str] = []
    sms_seen = {"ts": 0.0}                     # 首次检测到等验证码的时间点
    upload_seen = {"ts": 0.0}                  # 进入上传阶段的时间点
    risk_seen = {"ts": 0.0, "line": ""}        # 首次检测到风控/违规信号

    def reader(pipe):
        """把子进程输出同时写日志文件，并定期回写数据库，做到过程可观测。"""
        last_flush = 0.0
        flagged = False
        with log_path.open("w", encoding="utf-8", errors="replace") as fh:
            for raw in pipe:
                line = clean_line(raw)
                fh.write(line)
                fh.flush()
                chunks.append(line)

                if not sms_seen["ts"] and any(m in line for m in SMS_MARKERS):
                    sms_seen["ts"] = time.time()
                if not flagged and "等待验证码输入" in line:
                    flagged = True
                    db.execute("UPDATE targets SET needs_code=1 WHERE id=?", (target_id,))

                if UPLOAD_SPIN_MARKER in line and not upload_seen["ts"]:
                    upload_seen["ts"] = time.time()
                elif any(m in line for m in UPLOAD_DONE_MARKERS):
                    upload_seen["ts"] = 0.0

                if not risk_seen["ts"]:
                    low = line.lower()
                    hit = next((m for m in _RISK_LOWER if m in low), None)
                    if hit:
                        risk_seen["ts"] = time.time()
                        risk_seen["line"] = line.strip()

                now = time.time()
                if now - last_flush > 2:
                    last_flush = now
                    db.execute(
                        "UPDATE targets SET output=? WHERE id=?",
                        ("".join(chunks)[-4000:], target_id),
                    )

    try:
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        # 让子进程（快手等）等验证码的时长与控制台设置一致，避免两边各等一套
        env["SAU_SMS_WAIT_SECONDS"] = str(sms_wait)
        # 提交前账号页已校验登录态，发布时跳过上游的二次 cookie 校验，
        # 每平台省一次额外浏览器启动（实测 7~30 秒）。仅发布子进程生效，check 不受影响。
        env["SAU_SKIP_COOKIE_CHECK"] = "1"
        env["SAU_VERIFY_CODE_FILE"] = str(vcode)
        proc = subprocess.Popen(
            argv,
            cwd=str(db.ROOT_DIR),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=env,
        )
    except Exception as exc:                       # noqa: BLE001 兜底记录，不让线程退出
        return {"ok": False, "output": "", "returncode": None,
                "timeout": False, "sms": False, "upload": False,
                "error": f"启动失败：{exc}"}

    thread = threading.Thread(target=reader, args=(proc.stdout,), daemon=True)
    thread.start()
    timeout_hit = sms_hit = upload_hit = risk_hit = False
    deadline = time.time() + TASK_TIMEOUT
    while proc.poll() is None:
        now = time.time()
        if now > deadline:
            timeout_hit = True
            _kill_tree(proc)
            break
        if risk_seen["ts"]:
            # 平台已在提示风控/违规，立刻停，别让它继续点
            risk_hit = True
            _kill_tree(proc)
            break
        if vcode.exists():
            sms_seen["ts"] = 0.0           # 验证码已提交，重新开始计时
        elif sms_seen["ts"] and now - sms_seen["ts"] > sms_wait:
            sms_hit = True
            _kill_tree(proc)
            break
        if upload_seen["ts"] and now - upload_seen["ts"] > upload_wait:
            upload_hit = True
            _kill_tree(proc)
            break
        time.sleep(1)
    thread.join(timeout=10)

    output = "".join(chunks).strip()
    ok = (not timeout_hit) and (not sms_hit) and (not upload_hit) and (not risk_hit) \
        and proc.returncode == 0
    return {"ok": ok, "output": output, "returncode": proc.returncode,
            "timeout": timeout_hit, "sms": sms_hit, "upload": upload_hit,
            "risk": risk_hit, "risk_line": risk_seen["line"], "error": ""}


def _run_target(row) -> None:
    # 发布前先做编码体检：非 H.264 或分辨率过低的视频，抖音等平台的网页上传
    # 根本解码不了，会一直「上传失败→重试」到超时。这里先统一转成 H.264，
    # 同一任务的多个平台共用一次转码结果（media 内部已按文件加锁复用）。
    try:
        video_path = media.ensure_h264(
            row["video_path"],
            on_log=lambda msg: db.execute(
                "UPDATE targets SET output=? WHERE id=?", (msg + "\n", row["id"])),
        )
    except media.TranscodeError as exc:
        db.execute(
            "UPDATE targets SET status='failed', error=?, finished_at=? WHERE id=?",
            (str(exc), db.now(), row["id"]),
        )
        label = PLATFORM_LABEL.get(row["platform"], row["platform"])
        db.audit("system", "发布失败", f"任务#{row['task_id']}",
                 f"{label}/{row['account']}：视频预处理失败：{exc}")
        _refresh_task(row["task_id"])
        return

    try:
        argv = build_command(row, video_path, row["cover_path"])
    except ValueError as exc:
        # 参数不完整（例如 B 站缺分区）当场失败，不要进入子进程白跑一遍
        db.execute(
            "UPDATE targets SET status='failed', error=?, finished_at=? WHERE id=?",
            (str(exc), db.now(), row["id"]),
        )
        label = PLATFORM_LABEL.get(row["platform"], row["platform"])
        db.audit("system", "发布失败", f"任务#{row['task_id']}",
                 f"{label}/{row['account']}：{exc}")
        _refresh_task(row["task_id"])
        return
    db.execute("UPDATE targets SET command=?, needs_code=0 WHERE id=?", (" ".join(argv), row["id"]))

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = LOG_DIR / f"task{row['task_id']}_target{row['id']}.log"
    vcode = verify_code_path(row["platform"])
    sms_wait = max(30, int(db.get_setting("sms_wait_seconds") or 240))
    upload_wait = max(60, int(db.get_setting("upload_wait_seconds") or 300))

    final: dict = {}
    with platform_lock(row["platform"]):
        for attempt in range(1, MAX_ATTEMPTS + 1):
            vcode.unlink(missing_ok=True)   # 清掉上一轮残留，避免误用过期验证码
            final = _execute_once(argv, log_path, vcode, row["id"], sms_wait, upload_wait)
            if final["ok"]:
                break
            if attempt < MAX_ATTEMPTS and _is_transient_failure(final):
                label = PLATFORM_LABEL.get(row["platform"], row["platform"])
                db.audit(
                    "system", "自动重试",
                    f"任务#{row['task_id']}",
                    f"{label}/{row['account']}：命中瞬时故障，自动重试一次",
                )
                time.sleep(2)
                continue
            break

    output = final["output"]
    ok = final["ok"]
    error = final["error"]
    if final.get("risk"):
        error = (
            "检测到平台风控/违规提示，已立即停止，避免加重处罚（限流或封号）："
            f"{(final.get('risk_line') or '').strip()[:200]} 日志：{log_path}"
        )
    elif final["upload"]:
        error = (
            f"上传阶段超过 {upload_wait // 60} 分钟没有完成，脚本被中断。"
            "常见原因是页面被弹回首页/上传页刷新，而脚本仍在等「重新上传」标志。"
            f"建议先在有头窗口确认账号能正常进入上传页，再重试。日志：{log_path}"
        )
    elif final["sms"]:
        who = PLATFORM_LABEL.get(row["platform"], row["platform"])
        error = (
            f"{who}要求短信验证码，{sms_wait} 秒内没有收到输入，已中断。"
            f"请重新提交，并在任务详情页把收到的验证码填进去。日志：{log_path}"
        )
    elif final["timeout"]:
        error = f"执行超时（超过 {TASK_TIMEOUT // 60} 分钟），浏览器可能卡住。日志：{log_path}"
    elif not ok and not error:
        tail = output[-1500:]
        error = tail or f"退出码 {final['returncode']}，且没有任何输出。日志：{log_path}"

    vcode.unlink(missing_ok=True)
    db.execute(
        "UPDATE targets SET status=?, output=?, error=?, finished_at=?, needs_code=0 WHERE id=?",
        ("success" if ok else "failed", output[-4000:], error, db.now(), row["id"]),
    )
    label = PLATFORM_LABEL.get(row["platform"], row["platform"])
    db.audit(
        "system",
        "发布成功" if ok else "发布失败",
        f"任务#{row['task_id']}",
        f"{label}/{row['account']}" + ("" if ok else f"：{error[:200]}"),
    )
    _refresh_task(row["task_id"])


def _loop() -> None:
    while True:
        row = _claim_next()
        if row is None:
            time.sleep(2)
            continue
        # 每个平台最多一个在跑（_claim_next 已排除），把不同平台放到各自线程里
        # 并发执行；同平台的下一条会等该平台锁释放后再上手。
        threading.Thread(
            target=_run_target, args=(row,),
            name=f"publish-{row['platform']}-{row['id']}", daemon=True,
        ).start()


def start() -> None:
    global _worker_started
    if _worker_started:
        return
    _worker_started = True
    recover_stale()
    threading.Thread(target=_loop, name="publish-worker", daemon=True).start()
    threading.Thread(target=_auto_check_loop, name="auto-check-worker", daemon=True).start()


def check_account_locked(platform: str, alias: str) -> tuple[bool, str]:
    """真实启动一次无头浏览器校验登录态。

    **调用方必须已持有该平台的锁**（例如扫码登录流程内部，本就拿着锁），
    这里不再重复加锁，否则 non-reentrant 的 Lock 会把自己锁死。
    普通场景请改用下面的 check_account。
    """
    argv = [
        sys.executable, "-X", "utf8", str(db.ROOT_DIR / "sau_cli.py"),
        platform, "check", "--account", alias,
    ]
    try:
        proc = subprocess.run(
            argv, cwd=str(db.ROOT_DIR), capture_output=True,
            encoding="utf-8", errors="replace", timeout=CHECK_TIMEOUT,
            env={**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"},
        )
        text = ((proc.stdout or "") + (proc.stderr or "")).strip()
        return proc.returncode == 0 and "valid" in text.lower(), text[-1500:]
    except subprocess.TimeoutExpired:
        return False, f"检查超时（超过 {CHECK_TIMEOUT // 60} 分钟）"
    except Exception as exc:                       # noqa: BLE001
        return False, f"检查失败：{exc}"


def check_account(platform: str, alias: str) -> tuple[bool, str]:
    """检查登录态，会真实启动一次浏览器，因此和发布共用锁。"""
    with platform_lock(platform):
        return check_account_locked(platform, alias)


def _has_pending_publish() -> bool:
    """只探测队列里有没有待发布，不下单认领，供自动检查让路用。"""
    return db.one(
        "SELECT 1 FROM targets tg JOIN tasks tk ON tk.id = tg.task_id"
        " WHERE tg.status = 'pending' AND tk.status IN ('queued','approved','running')"
        " LIMIT 1"
    ) is not None


def _auto_check_due() -> bool:
    """是否到了该跑下一轮自动检查的时间。"""
    if db.get_setting("auto_check_enabled") == "0":
        return False
    try:
        hours = max(1, min(168, int(db.get_setting("auto_check_hours") or 24)))
    except (TypeError, ValueError):
        hours = 24
    try:
        last = float(db.get_setting("auto_check_last_run") or 0)
    except (TypeError, ValueError):
        last = 0.0
    return time.time() - last >= hours * 3600


def run_auto_check() -> bool:
    """对启用账号跑一轮无头登录态检查，结果写回账号表。

    返回 True 表示本轮完整跑完并已更新计时；返回 False 表示中途发现有待发布
    任务、主动让路（不更新计时，下一轮调度会再补）。
    """
    accounts = db.query("SELECT * FROM accounts WHERE enabled = 1 ORDER BY platform, id")
    for row in accounts:
        if _has_pending_publish():
            return False                      # 有活要先发，检查让路
        if not account_state.cookie_path(row["platform"], row["alias"]).exists():
            continue                          # 没 cookie 文件，跑 CLI 只会白启动一次浏览器
        ok, detail = check_account(row["platform"], row["alias"])
        db.execute(
            "UPDATE accounts SET last_check_at=?, last_check_ok=? WHERE id=?",
            (db.now(), 1 if ok else 0, row["id"]),
        )
        label = PLATFORM_LABEL.get(row["platform"], row["platform"])
        db.audit("system", "自动检查登录态", f"{label}/{row['alias']}",
                 "有效" if ok else detail[:300])
    db.set_setting("auto_check_last_run", str(time.time()))
    return True


def _auto_check_loop() -> None:
    while True:
        try:
            if _auto_check_due() and not _has_pending_publish():
                run_auto_check()
        except Exception:                       # noqa: BLE001 调度线程不能因单次异常退出
            pass
        time.sleep(AUTO_CHECK_TICK)


def login_hint(platform: str, alias: str) -> str:
    """给出一条能直接粘到本机终端执行的命令。

    `sau` 只装在项目的 .venv 里，没有进系统 PATH，所以在任意目录直接敲 `sau`
    会报「不是内部或外部命令 / 无法将"sau"项识别为 cmdlet」。这里一律带上
    相对路径；分两行（先 cd 再执行）是为了同时兼容 PowerShell 和 cmd，
    PowerShell 里运行当前目录的程序必须写 `.\\` 前缀。
    """
    arguments = f"{platform} login --account {alias}"
    if platform != "bilibili":
        # biliup 是交互式登录，没有 --headed；其他平台默认带窗口
        arguments += " --headed"

    repo_root = Path(__file__).resolve().parent.parent
    if sys.platform == "win32":
        return f'cd "{repo_root}"\n.\\.venv\\Scripts\\sau.exe {arguments}'
    return f'cd "{repo_root}"\n.venv/bin/sau {arguments}'
