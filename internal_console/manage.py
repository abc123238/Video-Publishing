"""人员与平台账号管理命令行。

    python -m internal_console.manage list
    python -m internal_console.manage adduser lisi 李四 submitter "Passw0rd!"
    python -m internal_console.manage passwd admin "NewPass!"

    python -m internal_console.manage accounts
    python -m internal_console.manage addaccount douyin company_main "公司官方抖音" "市场部-张三"
"""
from __future__ import annotations

import argparse
import getpass
import re
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from internal_console import auth, db, publisher  # noqa: E402

PLATFORM_LABEL = {
    "douyin": "抖音",
    "tencent": "视频号",
    "kuaishou": "快手",
    "xiaohongshu": "小红书",
    "bilibili": "B站",
}


def main() -> int:
    parser = argparse.ArgumentParser(prog="manage", description="工作台人员管理")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list", help="列出所有用户")
    p_add = sub.add_parser("adduser", help="新增用户")
    p_add.add_argument("username")
    p_add.add_argument("display_name")
    p_add.add_argument("role", choices=list(auth.ROLES))
    p_add.add_argument("password", nargs="?", help="留空则交互输入")
    p_pwd = sub.add_parser("passwd", help="重置密码")
    p_pwd.add_argument("username")
    p_pwd.add_argument("password", nargs="?")

    sub.add_parser("accounts", help="列出平台账号")
    p_acc = sub.add_parser("addaccount", help="新增平台账号")
    p_acc.add_argument("platform", choices=list(PLATFORM_LABEL))
    p_acc.add_argument("alias", help="英文别名，如 company_main")
    p_acc.add_argument("display_name", help="显示名，如 公司官方抖音")
    p_acc.add_argument("owner", nargs="?", default="", help="负责人，可省略")
    p_acc.add_argument("note", nargs="?", default="", help="备注，可省略")

    args = parser.parse_args()
    db.init_db()

    if args.cmd == "accounts":
        rows = db.query("SELECT * FROM accounts ORDER BY platform, alias")
        if not rows:
            print("还没有平台账号")
            return 0
        for r in rows:
            state = "可用" if r["last_check_ok"] == 1 else (
                "已失效" if r["last_check_ok"] == 0 else "未检查")
            print(f"{PLATFORM_LABEL.get(r['platform'], r['platform']):<4} "
                  f"{r['alias']:<16} {r['display_name'] or '-':<14} "
                  f"{r['owner'] or '-':<12} {state}")
        return 0

    if args.cmd == "addaccount":
        if not re.fullmatch(r"[A-Za-z0-9_\-]{1,40}", args.alias):
            print("别名只能用字母、数字、下划线、短横线", file=sys.stderr)
            return 1
        if db.one("SELECT id FROM accounts WHERE platform=? AND alias=?",
                  (args.platform, args.alias)):
            print("该平台下已存在同名账号", file=sys.stderr)
            return 1
        db.execute(
            "INSERT INTO accounts (platform, alias, display_name, owner, note) VALUES (?,?,?,?,?)",
            (args.platform, args.alias, args.display_name, args.owner, args.note),
        )
        label = PLATFORM_LABEL[args.platform]
        print(f"已添加 {label} 账号：{args.alias}（{args.display_name}）")
        if args.platform == "bilibili":
            print("B站走 biliup 交互式登录，请在本机终端执行（会打印二维码）：")
        else:
            print("下一步请在本机终端扫码登录（会弹出浏览器窗口），或直接在网页「账号」页点「扫码登录」：")
        print(f"    {publisher.login_hint(args.platform, args.alias)}")
        return 0

    if args.cmd == "list":
        rows = db.query("SELECT username, display_name, role, active, created_at FROM users ORDER BY id")
        if not rows:
            print("还没有用户，启动服务会自动创建 admin")
            return 0
        for r in rows:
            state = "启用" if r["active"] else "停用"
            print(f"{r['username']:<14} {r['display_name']:<10} "
                  f"{auth.ROLES.get(r['role'], r['role']):<6} {state}  {r['created_at']}")
        return 0

    password = args.password or getpass.getpass("请输入密码: ")
    if len(password) < 8:
        print("密码至少 8 位", file=sys.stderr)
        return 1

    if args.cmd == "adduser":
        if db.one("SELECT id FROM users WHERE username = ?", (args.username,)):
            print("用户名已存在", file=sys.stderr)
            return 1
        auth.create_user(args.username, password, args.display_name, args.role)
        print(f"已创建 {args.username}（{auth.ROLES[args.role]}）")
        return 0

    row = db.one("SELECT id FROM users WHERE username = ?", (args.username,))
    if not row:
        print("用户不存在", file=sys.stderr)
        return 1
    import hashlib
    import secrets
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 120_000).hex()
    db.execute("UPDATE users SET password_hash=?, salt=? WHERE id=?", (digest, salt, row["id"]))
    db.execute("DELETE FROM sessions WHERE username=?", (args.username,))
    print("密码已更新，该用户的登录会话已失效")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
