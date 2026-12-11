"""把发布失败翻译成人话，并判断「到底该不该让人去重新扫码」。

为什么需要它：早期只做了关键词扫描（错误文本里出现 "cookie"/"登录" 就提示重新扫码），
而发布失败时落库的是子进程输出的最后 1500 字，里面本来就有一句
「已识别到今日头条登录凭证…」。结果**任何**失败（包括「标题至少 2 字」这种本地校验）
都会被归因成登录态问题，误导性很强。

现在的规则：
1. 先从输出里挑出真正的报错行，而不是把整段日志当原因；
2. 按优先级分类：本地参数校验 > 风控 > 登录/授权 > 上传卡住 > 验证码 > 超时 > 未知；
3. 只有确实命中「登录/授权」类证据（401、未登录、会话过期、cookie 失效…）才判为 login。
   日志里那句「已识别到…登录凭证」不算证据。
"""
from __future__ import annotations

import re

# 平台对标题字数的硬性下限：头条 2 字起（1 个字在头条号里会被拒）
TITLE_MIN = {"toutiao": 2}

# 本地参数校验类：出现这些就说明是「填的东西不合规」，跟登录态无关
_VALIDATION_MARKERS = (
    "必须提供封面", "必须设置封面", "封面设为必填", "没有可用封面", "封面文件过大",
    "标题至少", "标题不能为空", "标题为空", "标题最多", "至少 2 字",
    "缺少", "必须指定分区", "未指定分区", "unrecognized arguments",
    "invalid choice", "参数不完整",
)

# 登录/授权类：只认明确表达「凭证不可用」的说法
_LOGIN_MARKERS = (
    "登录已失效", "登录失效", "登录状态已失效", "cookie 已失效", "cookie 失效",
    "cookie 过期", "cookie过期", "未登录", "请先登录", "请登录后", "重新登录",
    "会话已过期", "会话过期", "session expired", "unauthorized", "not login",
    "login required", "invalid cookie", "登录凭证失效", "扫码登录后重试",
    "401", "403 forbidden",
)

# 上传阶段卡住（我们自己检测的超时）
_UPLOAD_MARKERS = ("上传阶段超过", "正在努力上传视频", "上传失败")

# 报错行的特征：Python 异常末尾、CLI 自己的 ❌ 提示、带「错误/失败」的结论行
_CAUSE_RE = re.compile(
    r"(?:^|[\s:])(?:ValueError|RuntimeError|Exception|AssertionError|KeyError|"
    r"TimeoutError|TypeError|FileNotFoundError|playwright\._impl\._errors\.\w+):\s*.+",
)
_NOISE_PREFIX = (
    "已识别到", "临时目录", "正在启动", "正在打开", "点击", "等待", "输入", "已填写",
    "已保存", "cookie 更新", "上传进度", "INFO", "DEBUG",
)
_NOISE_ANY = ("浏览器临时目录已切到", "完整日志：", "[临时目录]")


def _clean(line: str) -> str:
    line = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", line)
    return line.strip()


def pick_cause(output: str, max_len: int = 400) -> str:
    """从子进程输出里挑出真正的报错行；挑不到就返回最后一行非空内容。"""
    lines = [_clean(ln) for ln in (output or "").splitlines()]
    lines = [ln for ln in lines if ln and not any(n in ln for n in _NOISE_ANY)]
    for ln in reversed(lines):
        if any(ln.startswith(p) for p in _NOISE_PREFIX):
            continue
        if _CAUSE_RE.search(ln):
            return ln[-max_len:]
        if ln.startswith("❌") or "错误：" in ln or "失败：" in ln:
            if not any(w in ln for w in ("上传失败，重新上传",)):
                return ln[-max_len:]
    for ln in reversed(lines):
        if not any(ln.startswith(p) for p in _NOISE_PREFIX):
            return ln[-max_len:]
    return ""


def classify(platform: str, error_text: str = "", output: str = "") -> dict:
    """返回 {kind, summary}。kind ∈ validation / risk / login / upload / unknown。"""
    cause = pick_cause(output)
    text = f"{error_text or ''}\n{cause}".lower()

    # 顺序即优先级：本地校验最确定，登录提示最容易被日志里的中性句子误触发
    if any(m.lower() in text for m in _VALIDATION_MARKERS):
        summary = cause or (error_text or "").strip()
        return {"kind": "validation", "summary": summary}

    if any(m.lower() in text for m in _LOGIN_MARKERS):
        return {"kind": "login", "summary": cause or (error_text or "").strip()}

    if any(m.lower() in text for m in _UPLOAD_MARKERS):
        return {"kind": "upload", "summary": cause or (error_text or "").strip()}

    summary = cause or (error_text or "").strip()
    return {"kind": "unknown", "summary": summary}


# 只有「标题/文案」类问题才值得打开「改文案重发」；封面、分区等问题改文案解决不了
_COPY_EDIT_MARKERS = ("标题", "title", "字数", "文案")


def copy_editable(kind: str, *texts: str) -> bool:
    """该失败是否适合用「改文案重发」解决：必须是标题/文案类校验失败。"""
    if kind != "validation":
        return False
    blob = " ".join(texts).lower()
    return any(m in blob for m in _COPY_EDIT_MARKERS)


def title_problem(platform: str, title: str, title_limit: int | None = None) -> str:
    """提交/重发前先查标题字数，能当场说清楚就不必白跑一次浏览器。"""
    clean = (title or "").strip()
    lo = TITLE_MIN.get(platform, 1)
    if len(clean) < lo:
        from .publisher import PLATFORM_LABEL

        return (f"「{PLATFORM_LABEL.get(platform, platform)}」标题至少 {lo} 字，"
                f"当前只有 {len(clean)} 字「{clean}」")
    if title_limit and len(clean) > int(title_limit):
        from .publisher import PLATFORM_LABEL

        return (f"「{PLATFORM_LABEL.get(platform, platform)}」标题最多 {title_limit} 字，"
                f"当前 {len(clean)} 字")
    return ""
