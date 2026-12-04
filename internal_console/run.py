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
    # 免密模式 = 无鉴权。一旦监听在非回环地址上，等于把五平台发布能力对全网裸奔，
    # 所以这里直接拒绝启动，而不是只打个警告。
    if os.environ.get("SAU_SOLO") == "1" and host not in ("127.0.0.1", "localhost"):
        sys.exit(
            f"[拒绝启动] 免密模式(SAU_SOLO=1)只能监听 127.0.0.1，当前为 {host!r}。\n"
            "免密实例绝不能对外暴露，请改用 127.0.0.1，或关闭免密模式并启用登录。"
        )
    uvicorn.run(app, host=host, port=port, log_level="info")
