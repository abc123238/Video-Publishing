"""公司内多机部署体检工具。

用法（在仓库根目录，用 .venv 里的 Python 跑）：
    .venv\\Scripts\\python.exe -X utf8 internal_console\\deploy\\prepare.py

体检会逐项检查换机器运行所需的东西，并打印「还差什么 / 怎么补」。
便携包用「启动工作台.exe」，开发机用 internal_console 目录下的脚本，不在桌面生成任何东西。
"""
from __future__ import annotations

import os
import socket
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _interpreter() -> Path:
    """定位要体检的解释器：便携包用包内 runtime\\python，开发机用 .venv。

    优先级：SAU_PYTHON 环境变量 > 包内 runtime\\python\\python.exe > .venv。
    """
    env = os.environ.get("SAU_PYTHON")
    if env:
        return Path(env)
    bundled = ROOT / "runtime" / "python" / "python.exe"
    if bundled.exists():
        return bundled
    return ROOT / ".venv" / "Scripts" / "python.exe"


VENV_PY = _interpreter()
IS_PORTABLE = (ROOT / "runtime" / "python" / "python.exe").exists() or bool(os.environ.get("SAU_PYTHON"))
DATA = ROOT / "internal_console" / "data"
COOKIES = ROOT / "cookies"
PLATFORMS = ["douyin", "tencent", "kuaishou", "xiaohongshu", "bilibili",
             "toutiao", "weibo"]

rows: list[tuple[str, bool, str, str]] = []


def check(name: str, ok: bool, detail: str, fix: str = "") -> bool:
    rows.append((name, ok, detail, fix))
    return ok


def dir_size(path: Path) -> str:
    if not path.exists():
        return "-"
    total = sum(f.stat().st_size for f in path.rglob("*") if f.is_file())
    return f"{total / 1024 / 1024:.0f} MB"


def inspect() -> list[str]:
    """返回待办（缺失项的修复建议）。"""
    ver = sys.version_info
    check("Python 版本", (3, 10) <= (ver.major, ver.minor) < (3, 13),
          f"{ver.major}.{ver.minor}.{ver.micro}（{Path(sys.executable).name}）",
          "项目要求 3.10~3.12；装 Python 3.12 后重建 .venv")

    check("运行环境" if IS_PORTABLE else "虚拟环境", VENV_PY.exists(),
          str(VENV_PY) if VENV_PY.exists() else "缺失",
          "便携包缺少 runtime\\python；开发机请 uv venv --python 3.12 && uv pip install -e .")

    if IS_PORTABLE:
        exe_launch = ROOT / "启动工作台.exe"
        exe_stop = ROOT / "停止工作台.exe"
        have_exe = exe_launch.exists() and exe_stop.exists()
        check("原生启动器", have_exe,
              "启动工作台.exe / 停止工作台.exe" if have_exe
              else "缺少原生 exe（构建时可能没装 gcc）",
              "重新构建便携包；或改用「启动工作台.vbs」启动")

    if VENV_PY.exists():
        r = subprocess.run(
            [str(VENV_PY), "-c", "import fastapi, uvicorn, patchright; print('ok')"],
            capture_output=True, text=True,
        )
        check("核心依赖", r.returncode == 0,
              "fastapi / uvicorn / patchright" if r.returncode == 0
              else ((r.stderr or "") + (r.stdout or "")).strip()[-120:],
              "重新构建便携包；或 uv pip install -e .")
    else:
        check("核心依赖", False, "跳过（无解释器）", "先准备运行环境")

    # Chromium：patchright 默认装在 %LOCALAPPDATA%\ms-playwright
    pw = Path(os.environ.get("PLAYWRIGHT_BROWSERS_PATH",
                             Path.home() / "AppData" / "Local" / "ms-playwright"))
    chromium = None
    if pw.exists():
        for d in sorted(pw.glob("chromium-*")):
            if (d / "INSTALLATION_COMPLETE").exists() or (d / "chrome-win64" / "chrome.exe").exists():
                chromium = d
    check("Chromium", chromium is not None,
          f"{chromium.name}（{dir_size(chromium)}）" if chromium else f"在 {pw} 下没找到",
          "拷贝本机 chromium-1208 目录；或运行 uv run patchright install chromium")

    # biliup：支持 SAU_BILIUP_BINARY 直接指定离线二进制
    bili = Path(os.environ.get(
        "SAU_BILIUP_BINARY",
        Path.home() / ".social-auto-upload" / "tools" / "biliup" / "windows-x86_64" / "biliup.exe",
    ))
    check("B站 biliup", bili.exists(),
          f"{bili}（{bili.stat().st_size / 1024 / 1024:.0f} MB）" if bili.exists() else "缺失",
          "拷贝 ~/.social-auto-upload/tools/biliup；或设置 SAU_BILIUP_BINARY")

    have = [p for p in PLATFORMS if list(COOKIES.glob(f"{p}_*.json"))]
    missing = [p for p in PLATFORMS if p not in have]
    check("平台登录态", len(missing) == 0,
          f"已登录 {len(have)}/5" + (f"，缺 {', '.join(missing)}" if missing else ""),
          "登录态不能跨机器复制，请在新机器网页「账号」页逐个扫码（B站走终端命令）")

    check("数据库", (DATA / "console.db").exists(),
          str(DATA / "console.db"),
          "服务首次启动会自动创建；要保留历史记录就把整个 data 目录一起拷过来")

    s = socket.socket()
    s.settimeout(0.5)
    busy = s.connect_ex(("127.0.0.1", 8770)) == 0
    s.close()
    check("8770 端口", not busy, "被占用（服务可能已在运行）" if busy else "空闲",
          "若不是本工作台，改 SAU_PORT 或停掉占用程序")

    try:
        ips = [ip for ip in socket.gethostbyname_ex(socket.gethostname())[2]
               if not ip.startswith("127.")]
    except OSError:
        ips = []
    check("内网 IP", bool(ips), ", ".join(ips) if ips else "未取到",
          "同事访问 http://<内网IP>:8770，需防火墙放行 TCP 8770")

    return [fix for _, ok, _, fix in rows if not ok and fix]


def main() -> None:
    print(f"仓库根目录：{ROOT}\n")
    todos = inspect()

    print(f"{'检查项':<16} {'结果':<6} 说明")
    print("-" * 92)
    for name, ok, detail, _ in rows:
        print(f"{name:<16} {'[OK]' if ok else '[!!]':<6} {detail}")

    if todos:
        print("\n还差这些（按提示补齐后重跑本脚本）：")
        for i, t in enumerate(dict.fromkeys(todos), 1):
            print(f"  {i}. {t}")
    elif IS_PORTABLE:
        print("\n全部就绪：双击「启动工作台.exe」即可（免登录、仅本机 127.0.0.1）。"
              "若被安全软件拦截，改用「启动工作台.vbs」。")
    else:
        print("\n全部就绪：服务随 Windows 登录自动在后台运行，浏览器打开 http://127.0.0.1:8770")
        print("自启项在 Windows「启动」文件夹：视频发布工作台.vbs（源文件 internal_console\\service.vbs）")


if __name__ == "__main__":
    main()
