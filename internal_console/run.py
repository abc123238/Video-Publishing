"""启动入口：python -m internal_console.run"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import uvicorn

if __package__ in (None, ""):                       # 允许 python internal_console/run.py
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from internal_console.app import app                # noqa: E402

if __name__ == "__main__":
    host = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("SAU_HOST", "127.0.0.1")
    port = int(sys.argv[2]) if len(sys.argv) > 2 else int(os.environ.get("SAU_PORT", "8770"))
    # 个人单机版没有登录鉴权。一旦监听在非回环地址上，等于把五平台发布能力对全网裸奔，
    # 所以无论传入什么地址，都强制收回 127.0.0.1。
    if host not in ("127.0.0.1", "localhost"):
        print(f"[提示] 个人单机版无登录，已将监听地址从 {host!r} 强制改为 127.0.0.1")
        host = "127.0.0.1"
    uvicorn.run(app, host=host, port=port, log_level="info")
