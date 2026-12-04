"""视频发布工作台 - 后台守护进程（无窗口，由 Windows 计划任务在登录时拉起）

做三件事：
  1. 用 python.exe + CREATE_NO_WINDOW 启动 uvicorn，输出写进 data/server.log；
  2. 守护：服务进程退出就自动重新拉起，开机后无需人工干预；
  3. 单实例：命名互斥体，计划任务被重复触发也不会起两份。

日常使用只需要浏览器打开 http://127.0.0.1:8770（收藏成书签即可），不点任何脚本。
"""
from __future__ import annotations

import ctypes
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# 便携包里没有 .venv，解释器由启动器通过 SAU_PYTHON 指到包内 runtime\python；
# 开发机不设该变量时仍回退 .venv，行为不变。
PY = Path(os.environ["SAU_PYTHON"]) if os.environ.get("SAU_PYTHON") \
    else ROOT / ".venv" / "Scripts" / "python.exe"
LOG = ROOT / "internal_console" / "data" / "server.log"
# 默认监听所有网卡，供同一办公室的局域网直连（登录模式，同事用账号登录）。
# 只想本机使用时可设环境变量 SAU_HOST=127.0.0.1 收回到回环地址。
HOST = os.environ.get("SAU_HOST", "0.0.0.0").strip()
PORT = int(os.environ.get("SAU_PORT", "8770"))
CHECK_SECONDS = 5

_MUTEX = None


def _single_instance() -> bool:
    """True = 本进程是唯一实例。"""
    global _MUTEX
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.restype = ctypes.c_void_p
        k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
        handle = k32.CreateMutexW(None, 0, "Local\\SauVideoConsoleService")
        if not handle:
            return True
        _MUTEX = handle                      # 保持引用，进程退出时系统释放
        return ctypes.get_last_error() != 183  # ERROR_ALREADY_EXISTS
    except Exception:
        return True


def port_open() -> bool:
    try:
        with socket.socket() as s:
            s.settimeout(0.5)
            return s.connect_ex(("127.0.0.1", PORT)) == 0
    except OSError:
        return False


def _note(msg: str) -> None:
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] [service] {msg}\n")
    except Exception:
        pass


def spawn() -> subprocess.Popen | None:
    LOG.parent.mkdir(parents=True, exist_ok=True)
    log = open(LOG, "ab", buffering=0)
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    try:
        return subprocess.Popen(
            [str(PY), "-m", "internal_console.run", HOST, str(PORT)],
            cwd=str(ROOT),
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except Exception as exc:
        _note(f"启动失败：{exc}")
        return None


def main() -> None:
    if not _single_instance():
        return

    if not PY.exists():
        _note(f"找不到 {PY}，请先重建 .venv")
        return

    _note(f"守护启动 host={HOST} port={PORT}")
    proc: subprocess.Popen | None = None

    while True:
        if proc is None or proc.poll() is not None:
            if proc is not None:
                _note(f"服务进程退出（code={proc.returncode}），准备重启")
            # 端口已被占用（比如 start_console.bat 正在排查）时不要抢
            if not port_open():
                proc = spawn()
        time.sleep(CHECK_SECONDS)


if __name__ == "__main__":
    main()
