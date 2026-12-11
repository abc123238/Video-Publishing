"""账号登录态的本地识别层。

设计原则：**识别不能启动浏览器**。页面一打开就要能看到各平台账号的登录态，
如果每个账号都真跑一次 cookie_auth，一个页面要等好几分钟，还会互相抢锁。

所以这里只做两件便宜的事：
1. 看 cookies/<platform>_<alias>.json 在不在、多大、什么时候更新的；
2. 解析文件里的 cookie 名，对照各平台"登录后才会有的关键 cookie"。

结论分几档：未登录 / 登录态不完整 / 待确认 / 可能过期 / 已登录。
能不能真正发布由发布流程自身校验——发布失败多半是登录过期，重新扫码即可。
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from . import db

COOKIES_DIR = db.ROOT_DIR / "cookies"

# 超过这个天数没更新，就提示"可能已过期"，但仍标成可用，避免误伤
STALE_HOURS = 24 * 7

# login: web    = 网页上能扫码，二维码可回传到页面
# login: terminal = 必须在本机终端交互（B站 biliup）
PLATFORM_LOGIN = {
    "douyin": {
        "label": "抖音",
        "mode": "web",
        "keys": ["sessionid", "sessionid_ss", "sid_tt"],
        "tip": "创作者中心网页登录，扫码后在手机上点确认即可。",
    },
    "tencent": {
        "label": "视频号",
        "mode": "web",
        "keys": ["sessionid", "wxuin", "slave_sid"],
        "tip": "视频号助手用微信扫码，需用绑定了视频号的那个微信。",
    },
    "kuaishou": {
        "label": "快手",
        "mode": "web",
        "keys": ["kuaishou.web.cp.api_st", "userId", "passToken"],
        "tip": "快手创作者服务平台登录，扫码后确认。",
    },
    "xiaohongshu": {
        "label": "小红书",
        "mode": "web",
        "keys": ["web_session", "a1", "websectiga"],
        "tip": "小红书创作服务平台登录，手机 App 扫码确认。",
    },
    "bilibili": {
        "label": "B站",
        "mode": "web",
        "keys": ["SESSDATA", "bili_jct"],
        "tip": "B站扫码登录，用 B站 App 扫网页上的二维码并确认即可，无需本机终端。",
    },
    "toutiao": {
        "label": "今日头条",
        "mode": "web",
        "keys": ["sessionid", "sid_tt", "uid_tt"],
        "tip": "头条号后台用抖音 App 扫码登录，扫码后手机上确认即可。",
    },
    "weibo": {
        "label": "微博",
        "mode": "web",
        "keys": ["SUB", "SUBP", "SSOLoginState"],
        "tip": "微博网页扫码登录，用微博 App 扫弹层里的二维码并确认。",
    },
}

STATE_LABEL = {
    "ok": "已登录",
    "unknown": "待确认",
    "stale": "可能已过期",
    "broken": "登录态不完整",
    "missing": "未登录",
}

# 排序用：越靠前越"需要处理"
_SEVERITY = {"missing": 1, "broken": 2, "stale": 3, "unknown": 3, "ok": 5}


def cookie_path(platform: str, alias: str) -> Path:
    return COOKIES_DIR / f"{platform}_{alias}.json"


def _cookie_names(path: Path) -> set[str] | None:
    """读出 cookie 名集合。兼容 playwright storage_state 与 biliup 两种格式。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    groups = []
    if isinstance(data.get("cookies"), list):            # playwright
        groups.append(data["cookies"])
    info = data.get("cookie_info")
    if isinstance(info, dict) and isinstance(info.get("cookies"), list):   # biliup
        groups.append(info["cookies"])
    if not groups:
        return None
    names: set[str] = set()
    for group in groups:
        for item in group:
            if isinstance(item, dict) and item.get("name"):
                names.add(str(item["name"]))
    return names


def _ago(hours: float) -> str:
    if hours < 1:
        return f"{max(1, int(hours * 60))} 分钟前"
    if hours < 24:
        return f"{int(hours)} 小时前"
    return f"{int(hours // 24)} 天前"


def describe(platform: str, alias: str) -> dict:
    """给出单个账号的登录态结论与页面提示文案（纯本地文件识别，不启动浏览器）。"""
    meta = PLATFORM_LOGIN.get(platform, {})
    label = meta.get("label", platform)
    mode = meta.get("mode", "web")
    path = cookie_path(platform, alias)
    login_cmd = (f"sau bilibili login --account {alias}" if platform == "bilibili"
                 else f"sau {platform} login --account {alias} --headed")

    info = {
        "platform": platform,
        "alias": alias,
        "platform_label": label,
        "login_mode": mode,
        "login_command": login_cmd,
        "cookie_file": str(path),
        "cookie_exists": False,
        "cookie_size": 0,
        "cookie_updated_at": None,
        "age_hours": None,
        "matched_keys": 0,
    }

    def done(state: str, hint: str, action: str) -> dict:
        info.update({
            "state": state,
            "state_label": STATE_LABEL[state],
            "severity": _SEVERITY[state],
            "hint": hint,
            "action": action,      # scan / terminal / none
        })
        return info

    # 1) 连文件都没有 —— 从没登录过
    if not path.exists():
        if mode == "terminal":
            return done("missing",
                        f"还没有 B站登录态。B站不支持网页代跑，请在本机终端执行 {login_cmd}，"
                        "扫码完成后即可发布。",
                        "terminal")
        return done("missing",
                    f"还没有{label}登录态。点「扫码登录」，二维码会直接显示在页面上，"
                    f"用{label} App 扫码即可。",
                    "scan")

    stat = path.stat()
    info["cookie_exists"] = True
    info["cookie_size"] = stat.st_size
    age = (time.time() - stat.st_mtime) / 3600
    info["age_hours"] = round(age, 1)
    info["cookie_updated_at"] = time.strftime("%Y-%m-%d %H:%M", time.localtime(stat.st_mtime))

    # 2) 文件在但读不出内容 —— 登录中途被打断
    names = _cookie_names(path)
    if names is None:
        return done("broken",
                    f"登录态文件存在但内容无法解析（{stat.st_size} 字节，{_ago(age)}更新），"
                    "多半是登录过程被中断。请重新登录一次。",
                    "terminal" if mode == "terminal" else "scan")

    keys = set(meta.get("keys", []))
    matched = len(names & keys)
    info["matched_keys"] = matched
    if keys and not matched:
        # 没匹配到关键 cookie 不代表一定没登录（平台可能改名），只提示一下，
        # 不阻断提交，避免误伤真正能用的账号
        return done("unknown",
                    f"文件里有 {len(names)} 个 cookie，但没识别到{label}的关键登录凭证"
                    f"（{('/'.join(sorted(keys)))}）。可能登录没完成，也可能只是平台改了 cookie 名；"
                    "先试着发布，失败就重新扫码登录。",
                    "scan")

    # 3) 本地识别认为可用（能否真正发布由发布流程自身校验）
    if age > STALE_HOURS:
        return done("stale",
                    f"登录态文件更新于 {_ago(age)}，平台侧可能已经过期。"
                    "发布失败的话，重新扫码登录即可。",
                    "scan")
    return done("ok",
                f"已识别到{label}登录凭证（{matched} 个关键 cookie，{_ago(age)}更新），可以直接发布；"
                "发布失败多半是登录过期，重新扫码即可。",
                "none")


def enrich(rows) -> list[dict]:
    """给账号列表补上登录态字段，供 /api/meta 与 /api/accounts 直接返回。"""
    out = []
    for row in rows:
        data = dict(row)
        data["login"] = describe(data.get("platform", ""), data.get("alias", ""))
        out.append(data)
    return out


def summary(accounts: list[dict]) -> dict:
    """按平台汇总，用于账号页顶部的"登录态总览"。"""
    by_platform: dict[str, dict] = {}
    for platform, meta in PLATFORM_LOGIN.items():
        by_platform[platform] = {
            "platform": platform,
            "label": meta["label"],
            "login_mode": meta["mode"],
            "accounts": 0,
            "ready": 0,
            "problems": [],
        }
    for acct in accounts:
        login = acct.get("login") or {}
        platform = acct.get("platform", "")
        bucket = by_platform.get(platform)
        if bucket is None:
            continue
        bucket["accounts"] += 1
        state = login.get("state", "missing")
        if state == "ok":
            bucket["ready"] += 1
        if state != "ok":
            bucket["problems"].append({
                "alias": acct.get("alias", ""),
                "display_name": acct.get("display_name") or acct.get("alias", ""),
                "state": state,
                "state_label": login.get("state_label", ""),
                "hint": login.get("hint", ""),
                "action": login.get("action", ""),
            })
    return {"platforms": list(by_platform.values())}
