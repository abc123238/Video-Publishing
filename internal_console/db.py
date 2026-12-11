"""SQLite 存储层：建表、连接与通用查询。

全部数据留在本机 data/ 目录，不依赖任何外部服务，便于内网部署和整机迁移。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
ROOT_DIR = BASE_DIR.parent          # social-auto-upload 仓库根目录
DATA_DIR = BASE_DIR / "data"
UPLOAD_DIR = DATA_DIR / "uploads"
DB_PATH = DATA_DIR / "console.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    display_name TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'submitter',
    password_hash TEXT NOT NULL,
    salt TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    platform TEXT NOT NULL,
    alias TEXT NOT NULL,
    display_name TEXT NOT NULL DEFAULT '',
    owner TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    last_check_at TEXT,
    last_check_ok INTEGER,
    note TEXT NOT NULL DEFAULT '',
    UNIQUE(platform, alias)
);

CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    video_path TEXT NOT NULL,
    cover_path TEXT,
    created_by TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    -- 旧审核流程遗留列：保留以兼容已有数据库，新流程不再写入
    reviewed_by TEXT,
    reviewed_at TEXT,
    review_comment TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS targets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    platform TEXT NOT NULL,
    account TEXT NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    tags TEXT NOT NULL DEFAULT '',
    schedule TEXT,
    short_title TEXT,
    category TEXT,
    tid INTEGER,
    as_draft INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    attempt INTEGER NOT NULL DEFAULT 0,
    command TEXT NOT NULL DEFAULT '',
    output TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    started_at TEXT,
    finished_at TEXT
);

CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    object TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS sessions (
    token TEXT PRIMARY KEY,
    username TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_targets_task ON targets(task_id);
CREATE INDEX IF NOT EXISTS idx_targets_status ON targets(status);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
"""


def now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def connect() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def init_db() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    with connect() as conn:
        conn.executescript(SCHEMA)
    _migrate()


def _migrate() -> None:
    """给已有数据库补列，避免升级时丢数据。"""
    cols = {r["name"] for r in query("PRAGMA table_info(targets)")}
    if "needs_code" not in cols:
        execute("ALTER TABLE targets ADD COLUMN needs_code INTEGER NOT NULL DEFAULT 0")
    if "tid" not in cols:
        # B 站投稿必须指定分区，其他平台留空
        execute("ALTER TABLE targets ADD COLUMN tid INTEGER")
    if "error_kind" not in cols:
        # 失败归类：validation/login/risk/upload/transcode/timeout/unknown
        # 用来决定「要不要提示用户去重新扫码」，避免把标题字数这类本地校验也归到登录态
        execute("ALTER TABLE targets ADD COLUMN error_kind TEXT NOT NULL DEFAULT ''")
    if "retry_now" not in cols:
        # 用户手动「改文案重发」时置 1：跳过同账号冷却，立刻排队；
        # 自动重排（任务级重试）仍然遵守冷却，避免连续轰炸平台
        execute("ALTER TABLE targets ADD COLUMN retry_now INTEGER NOT NULL DEFAULT 0")


def query(sql: str, params: tuple = ()) -> list[sqlite3.Row]:
    with connect() as conn:
        return conn.execute(sql, params).fetchall()


def one(sql: str, params: tuple = ()) -> sqlite3.Row | None:
    with connect() as conn:
        return conn.execute(sql, params).fetchone()


def execute(sql: str, params: tuple = ()) -> int:
    with connect() as conn:
        cur = conn.execute(sql, params)
        return cur.lastrowid or 0


def audit(actor: str, action: str, obj: str = "", detail: str = "") -> None:
    execute(
        "INSERT INTO audit (ts, actor, action, object, detail) VALUES (?,?,?,?,?)",
        (now(), actor, action, obj, detail),
    )


DEFAULT_SETTINGS = {
    "background_mode": "1",  # 1=后台静默（默认，需验证码时网页提醒）；0=弹出浏览器窗口可见运行
    "sms_wait_seconds": "240",  # 等待短信验证码输入的最长时间，超时则中断而不是空转
    "upload_wait_seconds": "300",  # 上传阶段最长等待，防止页面被弹回后无限空转
    "auto_check_enabled": "1",  # 后台定时对启用账号在线校验登录态
    "auto_check_hours": "24",   # 自动检查间隔（小时）
    "account_cooldown_minutes": "15",  # 同一账号两次发布尝试之间的最短间隔（分钟）
}


def get_setting(key: str, default: str | None = None) -> str:
    row = one("SELECT value FROM settings WHERE key = ?", (key,))
    if row is not None:
        return row["value"]
    return DEFAULT_SETTINGS.get(key, "") if default is None else default


def set_setting(key: str, value: str) -> None:
    execute(
        "INSERT INTO settings (key, value) VALUES (?, ?)"
        " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, str(value)),
    )

