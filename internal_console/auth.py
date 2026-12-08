"""账号、密码与会话。

内部工具，不引入额外依赖：PBKDF2 存密码，随机 token 存 sessions 表。
"""
from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timedelta

from fastapi import HTTPException, Request

from . import db

COOKIE_NAME = "sau_console"
# 工作台自身登录的保持天数。内网工具、单机使用，没必要每周重登；
# 同局域网多账号共享，30 天兼顾便利与安全，可按需再调长。
SESSION_DAYS = 30
ROLES = {"submitter": "使用人", "admin": "管理员"}


def _hash(password: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 120_000).hex()


def create_user(username: str, password: str, display_name: str, role: str) -> int:
    if role not in ROLES:
        raise ValueError(f"未知角色: {role}")
    salt = secrets.token_hex(16)
    return db.execute(
        "INSERT INTO users (username, display_name, role, password_hash, salt, created_at)"
        " VALUES (?,?,?,?,?,?)",
        (username, display_name, role, _hash(password, salt), salt, db.now()),
    )


def ensure_bootstrap_admin() -> str | None:
    """首次启动创建 admin，返回初始明文密码（仅首次）。"""
    if db.one("SELECT id FROM users LIMIT 1"):
        return None
    password = secrets.token_urlsafe(9)
    create_user("admin", password, "系统管理员", "admin")
    return password


def verify_login(username: str, password: str) -> db.sqlite3.Row | None:
    row = db.one("SELECT * FROM users WHERE username = ? AND active = 1", (username,))
    if not row:
        return None
    if secrets.compare_digest(row["password_hash"], _hash(password, row["salt"])):
        return row
    return None


def create_session(username: str) -> str:
    token = secrets.token_urlsafe(32)
    expires = (datetime.now() + timedelta(days=SESSION_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    db.execute(
        "INSERT INTO sessions (token, username, created_at, expires_at) VALUES (?,?,?,?)",
        (token, username, db.now(), expires),
    )
    return token


def drop_session(token: str) -> None:
    db.execute("DELETE FROM sessions WHERE token = ?", (token,))


def current_user(request: Request) -> db.sqlite3.Row:
    token = request.cookies.get(COOKIE_NAME, "")
    if not token:
        raise HTTPException(status_code=401, detail="未登录")
    row = db.one(
        "SELECT u.* FROM sessions s JOIN users u ON u.username = s.username"
        " WHERE s.token = ? AND s.expires_at > ? AND u.active = 1",
        (token, db.now()),
    )
    if not row:
        raise HTTPException(status_code=401, detail="会话已过期，请重新登录")
    return row


def require(user: db.sqlite3.Row, *roles: str) -> None:
    if user["role"] == "admin" or user["role"] in roles:
        return
    raise HTTPException(status_code=403, detail="没有该操作权限")
