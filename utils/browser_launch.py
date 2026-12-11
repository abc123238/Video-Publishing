# -*- coding: utf-8 -*-
"""浏览器启动兜底：不绑定某一种浏览器。

不同机器上可用的 Chromium 来源不一样：
  - 配了本地 Chrome（conf.LOCAL_CHROME_PATH 指向 chrome.exe）
  - 只有 playwright/patchright 自带的 chromium（channel="chromium"）
  - 只有 playwright 自带的 headless shell（默认启动即可）
  - 只有系统装的 Chrome / Edge

以前各上传器把其中一种写死，换台机器就报「Executable doesn't exist」或
「Chromium distribution 'chrome' is not found」。这里按可用性依次尝试，第一次成功
的方案缓存下来，同一进程里后续启动直接用，不再重复试错。
"""
from __future__ import annotations

import os
from pathlib import Path

from conf import LOCAL_CHROME_PATH

# 关掉后台节流/遮挡降频，并绕过系统代理直连。视频号、头条都踩过「窗口被遮挡后
# 上传进度不回调」「代理软件改写了系统代理导致登录卡住」的坑。
BASE_ARGS = [
    "--disable-background-timer-throttling",
    "--disable-backgrounding-occluded-windows",
    "--disable-renderer-backgrounding",
    "--disable-features=CalculateNativeWinOcclusion",
    "--no-proxy-server",
]

# headless -> 已成功的启动参数；None 表示还没试出来
_CACHED: dict[bool, dict] = {}
_LAST_ERROR: dict[bool, str] = {}


def _candidates(headless: bool) -> list[dict]:
    candidates: list[dict] = []
    chrome_path = (LOCAL_CHROME_PATH or "").strip()
    if chrome_path and Path(chrome_path).exists():
        candidates.append({"executable_path": chrome_path})
    # Playwright/patchright 自带的 chromium（部署包标准形态，不需要本机装 Google Chrome）
    candidates.append({"channel": "chromium"})
    # 默认启动（自带 chromium / headless shell 由 playwright 自行选择）
    candidates.append({})
    # 退到系统浏览器
    candidates.append({"channel": "chrome"})
    candidates.append({"channel": "msedge"})
    return candidates


async def launch_browser(
    playwright,
    headless: bool = True,
    args: list[str] | None = None,
    merge_base: bool = True,
    **kwargs,
):
    """按可用性依次尝试启动 Chromium，返回第一个能起来的 browser。

    args：调用方自己的额外参数。merge_base=True 时与 BASE_ARGS 合并；
    merge_base=False 时只用调用方给的参数（用于保持某些平台原有的代理/沙箱行为不变）。
    真的一台机器上没有任何可用浏览器时，抛出最后一次的错误。
    """
    key = bool(headless)
    launch_args: list[str] = list(BASE_ARGS) if merge_base else []
    for extra in args or []:
        if extra not in launch_args:
            launch_args.append(extra)

    ordered = _candidates(headless)
    cached = _CACHED.get(key)
    if cached is not None:
        ordered = [cached] + [c for c in ordered if c != cached]

    last_exc: Exception | None = None
    for candidate in ordered:
        try:
            browser = await playwright.chromium.launch(
                headless=headless, args=launch_args, **candidate, **kwargs
            )
            if _CACHED.get(key) != candidate:
                _CACHED[key] = candidate
            return browser
        except Exception as exc:  # 换下一种来源继续试
            last_exc = exc
            _LAST_ERROR[key] = str(exc).splitlines()[0][:160]
            continue

    raise RuntimeError(
        "没有可用的 Chromium：本机 Chrome、playwright 自带 chromium、系统 Chrome/Edge 都启动失败。"
        f"最后一次错误：{_LAST_ERROR.get(key, last_exc)}"
    )


def launch_strategy(headless: bool = True) -> str:
    """当前生效的启动来源，用于日志排查（'executable' / 'bundled' / 'chromium' / 'chrome' / 'msedge' / '未确定'）。"""
    cached = _CACHED.get(bool(headless))
    if cached is None:
        return "未确定"
    if "executable_path" in cached:
        return f"本地 Chrome: {cached['executable_path']}"
    return cached.get("channel", "playwright 自带 chromium")
