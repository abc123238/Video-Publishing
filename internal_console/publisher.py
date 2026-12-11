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

from . import db, failure, media

PLATFORM_LABEL = {
    "douyin": "抖音",
    "tencent": "视频号",
    "kuaishou": "快手",
    "xiaohongshu": "小红书",
    "bilibili": "B站",
    "toutiao": "今日头条",
    "weibo": "微博",
}

# 各平台封面参数不同：抖音/视频号用 --thumbnail-portrait（3:4 竖版），
# 快手/小红书/B站只有 --thumbnail（比例按各自要求，B 站建议 16:10）
THUMBNAIL_FLAG = {
    "douyin": "--thumbnail-portrait",
    "tencent": "--thumbnail-portrait",
    "kuaishou": "--thumbnail",
    "xiaohongshu": "--thumbnail",
    "bilibili": "--thumbnail",
    "toutiao": "--thumbnail",
    "weibo": "--thumbnail",
}

# B 站走 biliup，不是浏览器自动化，CLI 里没有 --headless/--headed，
# 多传这个参数会直接 unrecognized arguments 报错
NO_RUNTIME_FLAGS = {"bilibili"}

# 哪些平台的 upload-video 子命令真的接受 --schedule。
# 微博的 CLI 根本没有这个参数，无条件追加会 unrecognized arguments 直接失败，
# 所以这里必须白名单而不是黑名单（以后加平台不会踩同一个坑）。
SCHEDULE_PLATFORMS = {"douyin", "tencent", "kuaishou", "xiaohongshu", "bilibili", "toutiao"}
TASK_TIMEOUT = 30 * 60          # 单次上传上限，防止浏览器卡死占住队列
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

# 出现这些字样，说明平台在要求人工「扫码验证/扫码登录」——无头模式看不到二维码，
# 需要把浏览器窗口弹出来让用户扫码。命中后自动改用可见窗口重跑一次。
HUMAN_WINDOW_MARKERS = ("扫码验证", "扫码登录", "手机扫码", "扫描二维码")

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

# 正在运行的发布子进程，按 target_id 索引，供「取消发布」按需结束。
# _CANCELLED 记录被用户取消的 target，worker 收尾时据此把结果写成「已取消发布」。
_RUNNING: dict[int, subprocess.Popen] = {}
_CANCELLED: set[int] = set()
_RUNNING_LOCK = threading.Lock()


def platform_lock(platform: str) -> threading.Lock:
    """取某平台的浏览器锁；未知平台退回一把全局兜底锁。"""
    return _PLATFORM_LOCKS.get(platform, _FALLBACK_LOCK)


def cooldown_until(platform: str, account: str) -> str | None:
    """这个账号还要冷却多久，返回「预计开始时间」字符串；不在冷却里就返回 None。

    界面要显示它：`_claim_next` 会让刚失败过的账号等 N 分钟才再领任务，
    但以前前端只显示「排队中」，用户点了重试看到一动不动会以为卡死。
    """
    try:
        cooldown_min = int(db.get_setting("account_cooldown_minutes") or 15)
    except (TypeError, ValueError):
        cooldown_min = 15
    if cooldown_min <= 0:
        return None
    row = db.one(
        "SELECT MAX(finished_at) AS last FROM targets"
        " WHERE platform = ? AND account = ? AND finished_at IS NOT NULL",
        (platform, account),
    )
    last = (row["last"] if row else "") or ""
    if not last:
        return None
    try:
        last_dt = datetime.strptime(last, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    until = last_dt + timedelta(minutes=cooldown_min)
    if until <= datetime.now():
        return None
    return until.strftime("%H:%M")


def clean_line(line: str) -> str:
    return ANSI_FRAGMENT_RE.sub("", ANSI_RE.sub("", line))


def headed_enabled() -> bool:
    """是否弹出浏览器窗口运行（后台静默模式的“否”）。"""
    return db.get_setting("background_mode") == "0"


def _needs_human_window(result: dict) -> bool:
    """本次无头执行是否因「需要人工扫码/短信验证」而无法继续，应在可见窗口里重跑。"""
    if result.get("sms"):
        return True
    out = result.get("output") or ""
    return any(m in out for m in HUMAN_WINDOW_MARKERS)


def write_verify_code(code: str, platform: str) -> None:
    """交给上游的验证码：写文件是它在无终端环境下的唯一入口。"""
    verify_code_path(platform).write_text(code.strip(), encoding="utf-8")


def build_command(target, video_path: str, cover_path: str | None,
                  force_headed: bool = False) -> list[str]:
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
        argv.append("--headed" if (force_headed or headed_enabled()) else "--headless")

    if platform == "bilibili":
        tid = target["tid"] if "tid" in target.keys() else None
        if not tid:
            raise ValueError("B站发布必须指定分区（tid），请在提交时选择")
        argv += ["--tid", str(int(tid))]

    if target["schedule"]:
        if platform not in SCHEDULE_PLATFORMS:
            # 兜底：正常提交/重发时已在 API 层拦掉，这里防止其它入口绕过
            raise ValueError(
                f"{PLATFORM_LABEL.get(platform, platform)}不支持定时发布，请清空定时时间再试")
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
        # 冷却只挡「自动连发」：用户手动改文案重发时置了 retry_now=1，直接放行
        "   AND (tg.retry_now = 1 OR NOT EXISTS (SELECT 1 FROM targets t2"
        "       WHERE t2.platform = tg.platform AND t2.account = tg.account"
        "         AND t2.finished_at IS NOT NULL AND t2.finished_at > ?))"
        " ORDER BY tg.id LIMIT 1",
        (cutoff,),
    )
    if not row:
        return None
    db.execute(
        "UPDATE targets SET status='running', attempt=attempt+1, started_at=?, retry_now=0"
        " WHERE id=?",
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


def cancel_target(target_id: int) -> bool:
    """取消一条发布目标：标记取消并尽力结束正在跑的子进程树。

    返回 True 表示当时确实有进程在跑（已被结束）；False 表示它在排队或
    正处于两次尝试之间，worker 会在下次收尾时按 _CANCELLED 记为已取消。
    """
    with _RUNNING_LOCK:
        _CANCELLED.add(target_id)
        proc = _RUNNING.get(target_id)
    if proc is not None:
        _kill_tree(proc)
        return True
    return False


def was_cancelled(target_id: int) -> bool:
    with _RUNNING_LOCK:
        return target_id in _CANCELLED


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
                # 若验证码文件已存在（用户已提前提交），不要再亮「需要验证码」，否则会误报
                if not flagged and "等待验证码输入" in line and not vcode.exists():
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
        with _RUNNING_LOCK:
            _RUNNING[target_id] = proc
            cancelled_now = target_id in _CANCELLED
        if cancelled_now:               # 起进程前就被取消：立刻收手，别真发出去
            _kill_tree(proc)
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
    with _RUNNING_LOCK:
        _RUNNING.pop(target_id, None)

    output = "".join(chunks).strip()
    ok = (not timeout_hit) and (not sms_hit) and (not upload_hit) and (not risk_hit) \
        and proc.returncode == 0
    return {"ok": ok, "output": output, "returncode": proc.returncode,
            "timeout": timeout_hit, "sms": sms_hit, "upload": upload_hit,
            "risk": risk_hit, "risk_line": risk_seen["line"], "error": ""}


def _fail(row, error: str, kind: str = "") -> None:
    """记一次失败：error 写原因，error_kind 决定页面要不要提示重新扫码。"""
    db.execute(
        "UPDATE targets SET status='failed', error=?, error_kind=?, finished_at=? WHERE id=?",
        (error, kind, db.now(), row["id"]),
    )
    label = PLATFORM_LABEL.get(row["platform"], row["platform"])
    db.audit("system", "发布失败", f"任务#{row['task_id']}",
             f"{label}/{row['account']}：{error[:200]}")
    _refresh_task(row["task_id"])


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
        _fail(row, str(exc), "transcode")
        return

    # 标题字数这类本地校验当场判失败：省掉一次浏览器冷启动，也避免把
    # 「标题至少 2 字」这种明显原因混进登录态提示里。
    problem = failure.title_problem(row["platform"], row["title"])
    if problem:
        _fail(row, f"{problem}。请在发布记录里点「改文案重发」改好标题再发。", "validation")
        return

    # 没上传封面时用视频首帧自动截一张：微博后台把封面设为必填，不给就发不出去；
    # 其余平台不给就只能吃默认第一帧，主动截一张反而更可控。
    cover_path = row["cover_path"]
    if not cover_path and row["platform"] in media.COVER_RATIO:
        try:
            cover_path = media.extract_cover(
                video_path, row["platform"],
                on_log=lambda msg: db.execute(
                    "UPDATE targets SET output=? WHERE id=?", (msg + "\n", row["id"])),
            )
        except media.TranscodeError:
            cover_path = None      # 截不出来就别带，让平台自己取首帧
    else:
        # 重试旧任务：头条竖版视频若带着修复前的横版封面，重新截竖版封面，
        # 否则头条会裁成低清并弹「上传更清晰的封面」拦截发布。
        cover_path = media.ensure_cover_for_video(video_path, row["platform"], cover_path)

    try:
        argv = build_command(row, video_path, cover_path)
    except ValueError as exc:
        # 参数不完整（例如 B 站缺分区）当场失败，不要进入子进程白跑一遍
        _fail(row, str(exc), failure.classify(row["platform"], str(exc))["kind"] or "validation")
        return
    db.execute("UPDATE targets SET command=?, needs_code=0 WHERE id=?", (" ".join(argv), row["id"]))

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = LOG_DIR / f"task{row['task_id']}_target{row['id']}.log"
    vcode = verify_code_path(row["platform"])
    sms_wait = max(30, int(db.get_setting("sms_wait_seconds") or 240))
    # 上传看门狗须高于各平台自身的上传超时（快手内部等 480 秒），否则会在子进程
    # 自己超时/落盘诊断之前就被这里提前杀掉，看不到真正的卡点。故默认给到 10 分钟。
    upload_wait = max(60, int(db.get_setting("upload_wait_seconds") or 600))

    final: dict = {}
    with platform_lock(row["platform"]):
        vcode.unlink(missing_ok=True)   # 清掉上一轮残留，避免误用过期验证码
        final = _execute_once(argv, log_path, vcode, row["id"], sms_wait, upload_wait)
        # 瞬时故障（页面抖动等）：原有的一次自动重试
        for _ in range(MAX_ATTEMPTS - 1):
            if final["ok"] or was_cancelled(row["id"]) or not _is_transient_failure(final):
                break
            label = PLATFORM_LABEL.get(row["platform"], row["platform"])
            db.audit(
                "system", "自动重试",
                f"任务#{row['task_id']}",
                f"{label}/{row['account']}：命中瞬时故障，自动重试一次",
            )
            time.sleep(2)
            vcode.unlink(missing_ok=True)
            final = _execute_once(argv, log_path, vcode, row["id"], sms_wait, upload_wait)

        # 无头模式遇到必须人工的「扫码验证/短信验证」：自动改用可见窗口重跑一次，
        # 把浏览器窗口主动弹出来，让用户能看到二维码/验证框并完成验证，而不是静默失败。
        if (not final["ok"] and not headed_enabled() and not was_cancelled(row["id"])
                and _needs_human_window(final)):
            argv = build_command(row, video_path, cover_path, force_headed=True)
            label = PLATFORM_LABEL.get(row["platform"], row["platform"])
            db.audit(
                "system", "弹出可见窗口",
                f"任务#{row['task_id']}",
                f"{label}/{row['account']}：需要人工扫码/短信验证，已自动改用可见窗口重试，"
                "请在弹出的浏览器窗口完成验证",
            )
            vcode.unlink(missing_ok=True)
            final = _execute_once(argv, log_path, vcode, row["id"], sms_wait, upload_wait)

    output = final["output"]
    ok = final["ok"]
    error = final["error"]
    error_kind = ""
    if final.get("risk"):
        error_kind = "risk"
        error = (
            "检测到平台风控/违规提示，已立即停止，避免加重处罚（限流或封号）："
            f"{(final.get('risk_line') or '').strip()[:200]} 日志：{log_path}"
        )
    elif final["upload"]:
        error_kind = "upload"
        error = (
            f"上传阶段超过 {upload_wait // 60} 分钟没有完成，脚本被中断。"
            "常见原因是页面被弹回首页/上传页刷新，而脚本仍在等「重新上传」标志。"
            f"建议先在有头窗口确认账号能正常进入上传页，再重试。日志：{log_path}"
        )
    elif final["sms"]:
        error_kind = "sms"
        who = PLATFORM_LABEL.get(row["platform"], row["platform"])
        error = (
            f"{who}要求短信验证码，{sms_wait} 秒内没有收到输入，已中断。"
            f"请重新提交，并在任务详情页把收到的验证码填进去。日志：{log_path}"
        )
    elif final["timeout"]:
        error_kind = "timeout"
        error = f"执行超时（超过 {TASK_TIMEOUT // 60} 分钟），浏览器可能卡住。日志：{log_path}"
    elif not ok and not error:
        # 不再把最后 1500 字日志整段当原因（里面混着「已识别到…登录凭证」这类中性行，
        # 会被误判成登录问题）。先挑出真正的报错行，再按类型归类。
        cls = failure.classify(row["platform"], "", output)
        error_kind = cls["kind"]
        if cls["summary"]:
            error = f"{cls['summary']}\n完整日志：{log_path}"
        else:
            error = f"退出码 {final['returncode']}，且没有任何输出。日志：{log_path}"

    # 用户点了「取消发布」：不论子进程怎么退出，结果一律记成已取消
    if was_cancelled(row["id"]):
        ok = False
        error_kind = ""
        error = "已取消发布"

    vcode.unlink(missing_ok=True)
    db.execute(
        "UPDATE targets SET status=?, output=?, error=?, error_kind=?, finished_at=?,"
        " needs_code=0 WHERE id=?",
        ("success" if ok else "failed", output[-4000:], error,
         "" if ok else error_kind, db.now(), row["id"]),
    )
    with _RUNNING_LOCK:
        _CANCELLED.discard(row["id"])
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
