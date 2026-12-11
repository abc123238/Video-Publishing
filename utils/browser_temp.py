"""浏览器临时目录重定向。

问题现场（2026-12-09）：
    BrowserType.launch: EPERM: operation not permitted,
    mkdtemp 'C:\\Users\\honor\\AppData\\Local\\Temp\\playwright-artifacts-XXXXXX'

`%LOCALAPPDATA%\\Temp` 在部分 Windows 机器上会被安全软件、组策略或目录 ACL 限制
到「能写文件、不能建目录」，而 Playwright 启动浏览器时第一步就是 mkdtemp 建
artifacts / profile 目录，于是所有平台的扫码登录和发布都会在启动浏览器时直接失败，
报错却只指向 Temp，很难看出是环境问题。

对策：把 TMP/TEMP/TMPDIR 指向项目内一个确定可写的目录，再让 Playwright 启动。
Playwright 的 driver 会读进程环境里的 TEMP，所以在 import 阶段改掉即可，子进程
（publisher 拉起的 sau）也会继承。

可用 SAU_BROWSER_TEMP 覆盖默认位置（便携包、外置盘等场景）。
"""
from __future__ import annotations

import os
from pathlib import Path

from conf import BASE_DIR

_DEFAULT = Path(BASE_DIR) / "internal_console" / "data" / "tmp"

# 记一份，避免重复打印
_applied: str | None = None


def ensure_browser_temp(verbose: bool = True) -> Path:
    """确保浏览器临时目录存在，并把进程的 TMP/TEMP/TMPDIR 指过去。"""
    global _applied

    target = Path(os.environ.get("SAU_BROWSER_TEMP") or _DEFAULT)
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        # 连项目内目录都建不了就没法继续硬撑了，给出可操作的提示
        raise RuntimeError(
            f"无法创建浏览器临时目录 {target}：{exc}。"
            "请检查磁盘权限，或用环境变量 SAU_BROWSER_TEMP 指定一个可写目录。"
        ) from exc

    value = str(target)
    for name in ("TMP", "TEMP", "TMPDIR"):
        os.environ[name] = value

    if verbose and _applied != value:
        _applied = value
        print(f"[临时目录] 浏览器临时目录已切到 {value}", flush=True)
    return target
