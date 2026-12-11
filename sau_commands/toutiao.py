"""toutiao 的命令参数与执行逻辑。

头条号（今日头条）视频发布命令。
"""
from __future__ import annotations
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from uploader.toutiao_uploader.main import (
    TOUTIAO_PUBLISH_STRATEGY_IMMEDIATE,
    TOUTIAO_PUBLISH_STRATEGY_SCHEDULED,
    ToutiaoVideo,
    cookie_auth as toutiao_cookie_auth,
    toutiao_setup,
)
from sau_commands.arguments import (
    SCHEDULE_FORMAT,
    add_runtime_flags,
    existing_file_path,
    parse_tags,
    resolve_account_file,
    schedule_value,
)


def register(platform_parsers):
    """声明本平台命令、参数及合法选项。"""
    schedule_help = SCHEDULE_FORMAT.replace("%", "%%")
    toutiao_parser = platform_parsers.add_parser(
        "toutiao", help="Toutiao (今日头条) operations")
    toutiao_actions = toutiao_parser.add_subparsers(dest="action", required=True)

    for action_name in ("login", "check"):
        action_parser = toutiao_actions.add_parser(action_name, help=f"Toutiao {action_name}")
        action_parser.add_argument("--account", required=True, help="Toutiao user-defined account_name")
        if action_name == "login":
            add_runtime_flags(action_parser)

    toutiao_upload_video_parser = toutiao_actions.add_parser(
        "upload-video", help="Upload one video to Toutiao (also shows on Xigua)")
    toutiao_upload_video_parser.add_argument("--account", required=True, help="Toutiao user-defined account_name")
    toutiao_upload_video_parser.add_argument("--file", required=True, type=existing_file_path, help="Video file path")
    toutiao_upload_video_parser.add_argument("--title", required=True, help="Video title (2-30 chars)")
    toutiao_upload_video_parser.add_argument("--desc", default="", help="Optional video description (max 400 chars)")
    toutiao_upload_video_parser.add_argument("--tags", default="", help="Comma-separated tags, such as tag1,tag2")
    toutiao_upload_video_parser.add_argument("--schedule", type=schedule_value, help=f"Schedule time in {schedule_help}")
    toutiao_upload_video_parser.add_argument("--thumbnail", type=existing_file_path, help="Optional cover image path (16:9 recommended)")
    toutiao_upload_video_parser.add_argument(
        "--no-original", action="store_true",
        help="Do not declare original content (default: declare when the account has the privilege)")
    add_runtime_flags(toutiao_upload_video_parser)


@dataclass(slots=True)
class ToutiaoVideoUploadRequest:
    account_name: str
    video_file: Path
    title: str
    description: str
    tags: list[str]
    publish_date: datetime | int
    thumbnail_file: Path | None = None
    original: bool = True
    publish_strategy: str = TOUTIAO_PUBLISH_STRATEGY_IMMEDIATE
    debug: bool = True
    headless: bool = True


async def login_toutiao_account(account_name: str, headless: bool = True) -> dict:
    account_file = resolve_account_file("toutiao", account_name)
    return await toutiao_setup(str(account_file), handle=True, return_detail=True, headless=headless)


async def check_toutiao_account(account_name: str) -> bool:
    account_file = resolve_account_file("toutiao", account_name)
    if not account_file.exists():
        return False
    return await toutiao_cookie_auth(str(account_file))


async def upload_toutiao_video(request: ToutiaoVideoUploadRequest) -> Path:
    account_file = resolve_account_file("toutiao", request.account_name)
    is_ready = await toutiao_setup(str(account_file), handle=False)
    if not is_ready:
        raise RuntimeError(
            f"Toutiao cookie is missing or expired: {account_file}. "
            f"Run `sau toutiao login --account {request.account_name}` first."
        )

    app = ToutiaoVideo(
        title=request.title,
        file_path=str(request.video_file),
        tags=request.tags,
        publish_date=request.publish_date,
        account_file=str(account_file),
        desc=request.description,
        thumbnail_path=str(request.thumbnail_file) if request.thumbnail_file else None,
        original=request.original,
        publish_strategy=request.publish_strategy,
        debug=request.debug,
        headless=request.headless,
    )
    await app.toutiao_upload_video()
    return account_file


async def run(args):
    """执行本平台命令；发布结果由平台实现核验。"""
    if args.action == "login":
        result = await login_toutiao_account(args.account, headless=args.headless)
        if not result["success"]:
            raise RuntimeError(result["message"])
        print(f"Toutiao login flow completed: {result['account_file']}")
        return 0

    if args.action == "check":
        is_valid = await check_toutiao_account(args.account)
        print("valid" if is_valid else "invalid")
        return 0 if is_valid else 1

    publish_strategy = TOUTIAO_PUBLISH_STRATEGY_SCHEDULED if args.schedule else TOUTIAO_PUBLISH_STRATEGY_IMMEDIATE

    if args.action == "upload-video":
        request = ToutiaoVideoUploadRequest(
            account_name=args.account,
            video_file=args.file,
            title=args.title,
            description=args.desc,
            tags=parse_tags(args.tags),
            publish_date=args.schedule or 0,
            thumbnail_file=args.thumbnail,
            original=not args.no_original,
            publish_strategy=publish_strategy,
            debug=args.debug,
            headless=args.headless,
        )
        await upload_toutiao_video(request)
        print(f"Toutiao video upload submitted: {request.video_file}")
        return 0

    raise RuntimeError(f"Unsupported Toutiao action: {args.action}")
