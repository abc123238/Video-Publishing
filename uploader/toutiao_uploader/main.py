# -*- coding: utf-8 -*-
"""头条号（今日头条）视频发布器。

与视频号（tencent_uploader）的结构差异，改版时优先看这里：
1. 头条号是独立路由的多页面应用，发布页可以直接 goto；不像视频号必须先点首页
   的「发表视频」按钮触发客户端跳转，否则表单是空壳。
2. 发布页有「内容同步 - 同步到抖音」开关。它一旦开着，工作台自己再发一条抖音
   目标，抖音上就会出现两条重复视频。这里默认强制关闭，关不掉直接报错失败——
   宁可不发，也不重复发。
3. 标题 2~30 字、简介 ≤400 字，超出会被前端截断或拒绝提交，这里先本地收敛再填。
4. 表单是 React 渲染，DOM 结构和类名会变，所以选择器全部按「文案 + 多路兜底」
   写，失败时落截图和现场信息（_dump_scene），方便按日志校准，不靠猜类名。
"""
from __future__ import annotations

import asyncio
import base64
import inspect
import os
import re
import time
from datetime import datetime
from pathlib import Path

from patchright.async_api import Page
from patchright.async_api import Playwright
from patchright.async_api import async_playwright

from conf import BASE_DIR, DEBUG_MODE, LOCAL_CHROME_HEADLESS, LOCAL_CHROME_PATH
from uploader.base_video import BaseVideoUploader
from utils.log import toutiao_logger
from utils.browser_launch import launch_browser
from utils.login_qrcode import qr_png_bytes, wait_for_qr_element

TOUTIAO_LOGIN_URL = "https://mp.toutiao.com/auth/page/login"
TOUTIAO_HOME_URL = "https://mp.toutiao.com/profile_v4/index"
# 头条号视频发布页（路由名沿用历史带 xigua 字样，实际只发布到今日头条）。
TOUTIAO_UPLOAD_URL = "https://mp.toutiao.com/profile_v4/xigua/upload-video"
TOUTIAO_MANAGE_URL = "https://mp.toutiao.com/profile_v4/manage/content/video"

TOUTIAO_PUBLISH_STRATEGY_IMMEDIATE = "immediate"
TOUTIAO_PUBLISH_STRATEGY_SCHEDULED = "scheduled"

TOUTIAO_TITLE_LIMIT = 30      # 平台要求 2~30 字
TOUTIAO_DESC_LIMIT = 400      # 简介上限
UPLOAD_TIMEOUT_SECONDS = 10 * 60
LOG_DIR = Path(BASE_DIR) / "logs"

# 未登录时的页面特征：头条号会把任何 profile_v4 路由 302 到登录页
LOGGED_OUT_URL_MARKERS = ("/auth/page/login", "/auth/")
LOGGED_OUT_TEXT_MARKERS = ("扫码登录", "手机号登录", "密码登录", "登录后可发布")

# 账号信息没完善时，头条号只在顶部挂一条横幅：发布按钮照样能点、页面也可能出现
# 「发布成功」字样，但内容根本不会入库（作品管理 0 条、草稿箱 0 条）。
# 这是最容易被误判成「发布成功」的情况，必须在点发布前就拦住。
NO_PUBLISH_RIGHTS_MARKERS = ("请完善账号信息", "解锁发布文章、视频等权益功能")

# 工作台（internal_console/publisher.py）靠这两句判断「上传阶段在空转」和
# 「上传已完成」，所以文案必须原样保留，不能改。
UPLOAD_SPIN_TEXT = "正在努力上传视频"
UPLOAD_DONE_TEXT = "视频已经传完啦"

# 上传落地判定文案。关键坑：头条上传【成功】后，已上传文件右侧会出现
# 「重新上传 / 删除」按钮，让用户替换视频——所以「重新上传」本身是成功页的
# 正常 UI，绝不能当失败信号。真正的失败看明确的「上传失败」文案。
UPLOAD_SUCCESS_MARKERS = ("上传成功", "视频上传完成", "上传完成")
UPLOAD_FAILURE_MARKERS = ("上传失败", "上传出错", "上传异常")
UPLOAD_PENDING_MARKERS = ("上传中", "正在上传", "努力上传")


def classify_upload_text(text: str) -> str:
    """按页面文案判定上传状态：done / failed / pending / unknown。

    成功优先于失败：成功页同时含「上传成功」和「重新上传」按钮，必须先认成功。
    """
    if any(m in text for m in UPLOAD_SUCCESS_MARKERS):
        return "done"
    if any(m in text for m in UPLOAD_FAILURE_MARKERS):
        return "failed"
    if any(m in text for m in UPLOAD_PENDING_MARKERS):
        return "pending"
    return "unknown"


def _msg(emoji: str, text: str) -> str:
    return f"{emoji} {text}"


def _resolve_account_file(account_file: str | Path) -> str:
    path = Path(account_file).expanduser()
    if path.is_absolute():
        return str(path)

    if len(path.parts) == 1:
        return str((Path(BASE_DIR) / "cookies" / "toutiao_uploader" / path).resolve())

    return str(path.resolve())


async def _emit_qrcode_callback(qrcode_callback, payload: dict):
    if not qrcode_callback:
        return

    callback_result = qrcode_callback(payload)
    if inspect.isawaitable(callback_result):
        await callback_result


def _build_login_result(
    success: bool,
    status: str,
    message: str,
    account_file: str,
    qrcode: dict | None = None,
    current_url: str = "",
) -> dict:
    return {
        "success": success,
        "status": status,
        "message": message,
        "account_file": str(account_file),
        "qrcode": qrcode,
        "current_url": current_url,
    }


async def _first_visible(page: Page, selectors: list[str], timeout: int = 3000):
    """按顺序试选择器，返回第一个可见元素；全都没有则返回 None。"""
    for selector in selectors:
        try:
            locator = page.locator(selector).first
            if not await locator.count():
                continue
            if await locator.is_visible():
                return locator
        except Exception:
            continue
    return None


async def _exact_button(page: Page, text: str):
    """按「精确文案」找按钮。

    不能用 `button:has-text("发布")`：它会命中「定时发布」「发布视频」等，
    2026-12-10 就是因此误点了定时发布，视频只停在弹窗里没有真正提交。
    先用可访问名精确匹配，再退回 `text-is`（兼容自绘按钮 / role 丢失）。
    """
    candidates = [
        lambda: page.get_by_role("button", name=text, exact=True),
        lambda: page.locator(
            f'button:text-is("{text}"), div[role="button"]:text-is("{text}")'
        ),
    ]
    for build in candidates:
        try:
            locator = build()
            if not await locator.count():
                continue
            first = locator.first
            if await first.is_visible():
                return first
        except Exception:
            continue
    return None


async def _dismiss_publish_dialogs(page: Page) -> dict:
    """点掉提交后可能弹出的干扰弹窗，返回被取消的弹窗类型。

    - 作品同步授权：不额外授权同步到懂车帝/住小帮。
    - 定时发布：非定时发布任务却弹出时取消，交给调用方重新点精确「发布」。
    - 封面分辨率不足：竖版视频配横版封面时头条弹「上传更清晰的封面」拦截发布，
      识别出来交给调用方报明确原因，不空等到超时。
    """
    return await page.evaluate(
        """() => {
            const out = {sync: false, schedule: false, cover_quality: false};
            const modals = [...document.querySelectorAll(
                '.byte-modal-wrapper, [role="dialog"], [class*="modal-wrapper"], [class*="dialog"]'
            )].filter(m => m.offsetWidth || m.offsetHeight);
            for (const m of modals) {
                const txt = m.innerText || '';
                const cancel = [...m.querySelectorAll('button')].find(
                    b => (b.innerText || '').trim() === '取消');
                if (/更清晰的封面|分辨率较低|建议上传分辨率/.test(txt)) {
                    out.cover_quality = true;
                    if (cancel) cancel.click();
                    continue;
                }
                if (!cancel) continue;
                if (txt.includes('作品同步授权')) {
                    cancel.click();
                    out.sync = true;
                } else if (txt.includes('定时发布')) {
                    cancel.click();
                    out.schedule = true;
                }
            }
            return out;
        }"""
    )


async def _first_visible_across_frames(page: Page, selectors: list[str]):
    """跨 frame 找元素：头条的登录/发布表单有可能挂 iframe，抖音 SSO 也是一层。"""
    for frame in page.frames:
        for selector in selectors:
            try:
                locator = frame.locator(selector).first
                if await locator.count() and await locator.is_visible():
                    return locator
            except Exception:
                continue
    return None


async def _shortest_container(page: Page, text: str, max_len: int = 120):
    """找到包含某段文案的「最小」容器。

    `div:has-text("声明原创")` 命中的第一个往往是整个表单容器，点它中心位置可能
    点到旁边另一个开关（比如把「同步到抖音」打开了）。按文本长度筛选，最短的那个
    才是这一行本身。
    """
    best = None
    best_len = 10 ** 6
    for candidate in await page.locator(f'div:has-text("{text}")').all():
        try:
            inner = (await candidate.inner_text()).strip()
        except Exception:
            continue
        length = len(inner)
        if 0 < length <= max_len and length < best_len:
            best, best_len = candidate, length
    return best


async def _page_text(page: Page) -> str:
    try:
        return await page.inner_text("body")
    except Exception:
        return ""


async def _is_logged_out(page: Page) -> bool:
    url = page.url or ""
    if any(marker in url for marker in LOGGED_OUT_URL_MARKERS):
        return True
    text = await _page_text(page)
    return any(marker in text for marker in LOGGED_OUT_TEXT_MARKERS)


async def _ensure_publish_rights(page: Page) -> None:
    """发布权益前置检查：账号没完善信息时，发出去也是白费一次上传。"""
    text = await _page_text(page)
    if any(marker in text for marker in NO_PUBLISH_RIGHTS_MARKERS):
        await _dump_scene(page, "no_publish_rights")
        raise RuntimeError(
            "头条号账号信息未完善（未实名/资料不全），「发布文章、视频」权益还没解锁："
            "请先到头条号后台点顶部「立即完善」完成实名认证。"
            "在此之前点发布只会白传一次，内容不会出现在作品管理里"
        )


async def _topic_input_by_label(page: Page):
    """按「话题」这个标签找到右边的输入框。

    新版头条的话题行长这样：左边一个 label 写「话题」，右边 input 的
    placeholder 是「请输入」，旁边还有「还可以添加10个话题」的小字。
    所以先找文本节点，再取同一行里最近的可见 input。
    """
    try:
        handle = await page.evaluate_handle(
            """() => {
                const labels = [...document.querySelectorAll('label,div,span')].filter(
                    e => (e.innerText || '').trim() === '话题'
                         && (e.offsetWidth || e.offsetHeight)
                         && e.children.length === 0);
                for (const l of labels) {
                    let row = l.parentElement;
                    for (let i = 0; i < 4 && row; i++) {
                        const input = [...row.querySelectorAll('input')].find(
                            el => (el.offsetWidth || el.offsetHeight)
                                  && !el.readOnly && !el.disabled);
                        if (input) return input;
                        row = row.parentElement;
                    }
                }
                return null;
            }"""
        )
        el = handle.as_element()
        return el
    except Exception:
        return None


async def _dump_scene(page: Page, tag: str) -> str:
    """把现场落盘：截图 + 当前 URL + 关键元素计数。

    头条表单是 React 渲染、类名带 hash，选择器失效时只看报错字符串没法区分
    「没登录 / 页面没加载完 / 平台改版」，截图能一眼分辨。
    """
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    shot = LOG_DIR / f"toutiao_{stamp}_{tag}.png"
    try:
        await page.screenshot(path=str(shot), full_page=False)
    except Exception:
        shot = Path("(截图失败)")

    counts = {}
    for label, selector in (
        ("file_input", 'input[type="file"]'),
        ("title_input", 'input[placeholder*="标题"]'),
        ("desc_textarea", 'textarea[placeholder*="简介"]'),
        ("buttons", "button"),
    ):
        try:
            counts[label] = await page.locator(selector).count()
        except Exception:
            counts[label] = "?"

    detail = f"url={page.url} 元素计数={counts} 截图={shot}"
    toutiao_logger.warning(_msg("🧭", f"现场信息[{tag}]：{detail}"))
    return detail


async def cookie_auth(account_file) -> bool:
    """无头打开后台首页，判断 cookie 是否还能进创作中心。"""
    if not os.path.exists(account_file):
        return False

    async with async_playwright() as playwright:
        browser = await launch_browser(playwright, headless=True)
        context = await browser.new_context(storage_state=account_file)
        try:
            page = await context.new_page()
            await page.goto(TOUTIAO_HOME_URL, timeout=60000, wait_until="domcontentloaded")
            await page.wait_for_timeout(2500)
            return not await _is_logged_out(page)
        except Exception:
            return False
        finally:
            await context.close()
            await browser.close()


# 二维码候选：头条登录页用 img(data url) 或 canvas 两种渲染方式，
# 不同账号（抖音扫码 / 手机号）落到的 tab 也不同，所以要多路试。
QRCODE_SELECTORS = (
    'div[class*="qrcode"] img',
    'div[class*="qr"] canvas',
    'canvas',
    'img[src^="data:image"]',
)


async def _capture_qrcode(page: Page, account_file: str, element=None) -> dict | None:
    """截二维码并转成 data url 回传给网页弹层。

    用户元素截图而不是解析 src：canvas 没有 src，img 的 data url 可能被加密成
    一像素占位图，只有真截图才一定扫得出来。

    element 可由调用方传入（wait_for_qr_element 已经等到过它）。不传时这里重新跨
    frame 查找——头条登录页 frame 多，重复遍历本身就要好几秒，能省则省。
    """
    t0 = time.monotonic()
    if element is None:
        element = await _first_visible_across_frames(page, list(QRCODE_SELECTORS))
    if element is None:
        return None
    find_cost = time.monotonic() - t0

    try:
        box = await element.bounding_box()
        if not box or box["width"] < 80 or box["height"] < 80:
            return None
        t1 = time.monotonic()
        # 先走「直接取像素」：canvas / data:image 的 img 一条 eval 就够，不受字体加载卡住
        png = await qr_png_bytes(page, element)
        if not png:
            return None
    except Exception as exc:
        toutiao_logger.warning(_msg("⚠️", f"二维码截图失败：{exc}"))
        return None
    shot_cost = time.monotonic() - t1

    qrcode_path = Path(account_file).with_suffix(".qrcode.png")
    try:
        qrcode_path.write_bytes(png)
    except Exception:
        pass

    toutiao_logger.info(_msg("📸", f"二维码取图：定位 {find_cost:.1f}s，出图 {shot_cost:.1f}s，{len(png) // 1024}KB"))
    data_url = "data:image/png;base64," + base64.b64encode(png).decode("ascii")
    return {"image_path": str(qrcode_path), "image_data_url": data_url}


async def _wait_for_login(page: Page, account_file: str, poll_interval: int = 3,
                          max_checks: int = 100, qrcode_callback=None) -> dict:
    for _ in range(max_checks):
        await page.wait_for_timeout(poll_interval * 1000)
        try:
            if not await _is_logged_out(page):
                return _build_login_result(True, "success", "登录成功", account_file,
                                           current_url=page.url)
        except Exception:
            # 页面正在跳转时 inner_text 会抛「context destroyed」，不算失败
            continue

        # 二维码过期会自动刷新，重新截一张，避免用户扫的是失效码
        if qrcode_callback and (_ % 20) == 10:
            qr = await _capture_qrcode(page, account_file)
            if qr:
                await _emit_qrcode_callback(qrcode_callback, {"image_data_url": qr["image_data_url"]})

    return _build_login_result(False, "timeout", "等待扫码超时", account_file,
                               current_url=page.url)


async def toutiao_cookie_gen(
    account_file,
    qrcode_callback=None,
    poll_interval: int = 3,
    max_checks: int = 100,
    headless: bool = LOCAL_CHROME_HEADLESS,
):
    account_file = _resolve_account_file(account_file)
    Path(account_file).parent.mkdir(parents=True, exist_ok=True)

    async with async_playwright() as playwright:
        browser = await launch_browser(playwright, headless=headless)
        context = await browser.new_context()
        result = _build_login_result(False, "failed", "头条号登录失败", account_file)
        try:
            page = await context.new_page()
            # wait_until="commit"：文档一提交就返回，不等 domcontentloaded/load。
            # 后面本来就轮询二维码元素，页面没画完也会在轮询里等到，白等一次加载没意义。
            await page.goto(TOUTIAO_LOGIN_URL, timeout=120000, wait_until="commit")
            # 原来固定等 3 秒；改成二维码一渲染就截，出码时间通常能压到 1~2 秒
            started = time.monotonic()
            qr_element = await wait_for_qr_element(page, list(QRCODE_SELECTORS), timeout_ms=12000)
            if qr_element is not None:
                toutiao_logger.info(_msg("⚡", f"二维码已渲染，用时 {time.monotonic() - started:.1f}s"))
            else:
                toutiao_logger.warning(_msg("⚠️", "12 秒内没等到二维码元素，仍尝试截图"))

            qrcode_info = await _capture_qrcode(page, account_file, element=qr_element)
            if qrcode_info:
                await _emit_qrcode_callback(qrcode_callback,
                                            {"image_data_url": qrcode_info["image_data_url"]})
                toutiao_logger.info(_msg("🧍", "请用抖音 App 扫码并在手机上确认登录"))
            else:
                toutiao_logger.warning(_msg("⚠️", "没截到二维码，请在弹出窗口中直接扫码"))

            result = await _wait_for_login(
                page, account_file,
                poll_interval=poll_interval,
                max_checks=max_checks,
                qrcode_callback=qrcode_callback,
            )
            if result["success"]:
                await asyncio.sleep(2)
                await context.storage_state(path=account_file)
                if not await cookie_auth(account_file):
                    result = _build_login_result(
                        False, "cookie_invalid",
                        "扫码流程结束，但 cookie 校验失败（可能只完成了抖音登录、头条号未授权）",
                        account_file, qrcode_info, page.url,
                    )
            return result
        except Exception as exc:
            return _build_login_result(False, "failed", str(exc), account_file,
                                       current_url=page.url if "page" in locals() else "")
        finally:
            if not result["success"]:
                toutiao_logger.error(_msg("😢", f"登录失败: {result['message']}"))
            await context.close()
            await browser.close()


async def toutiao_setup(
    account_file,
    handle=False,
    return_detail=False,
    qrcode_callback=None,
    headless: bool = LOCAL_CHROME_HEADLESS,
    force_login: bool = False,
):
    """统一入口：检查 cookie → 如无效且 handle=True 则触发扫码登录。

    force_login=True 时跳过 cookie_auth 的额外浏览器启动（用户主动点扫码就是想要
    新登录，先探一次旧 cookie 只是让二维码晚 5~8 秒出来）。
    """
    account_file = _resolve_account_file(account_file)
    if not force_login:
        if os.path.exists(account_file) and await cookie_auth(account_file):
            result = _build_login_result(True, "cookie_valid", "cookie有效", account_file)
            return result if return_detail else True

    if not handle:
        result = _build_login_result(False, "cookie_invalid", "cookie文件不存在或已失效", account_file)
        return result if return_detail else False

    toutiao_logger.info(_msg("🥹", "准备打开浏览器扫码登录"))
    result = await toutiao_cookie_gen(account_file, qrcode_callback=qrcode_callback, headless=headless)
    return result if return_detail else result["success"]


def _read_verify_code(code_file: str) -> str:
    """读验证码文件（工作台写、这里读），没有就返回空。

    头条号部分账号在首次发文或异地登录时会要短信验证码。工作台已把「等待验证码
    输入」当作信号弹输入框，所以下面等码时要原样打印这句话。
    """
    if os.path.exists(code_file):
        try:
            with open(code_file, encoding="utf-8") as file_obj:
                return file_obj.read().strip()
        except OSError:
            return ""
    return ""


class ToutiaoBaseUploader(BaseVideoUploader):
    def __init__(
        self,
        publish_date: datetime | int,
        account_file,
        publish_strategy: str = TOUTIAO_PUBLISH_STRATEGY_IMMEDIATE,
        debug: bool = DEBUG_MODE,
        headless: bool = LOCAL_CHROME_HEADLESS,
    ):
        self.publish_date = publish_date
        self.account_file = _resolve_account_file(account_file)
        self.publish_strategy = publish_strategy
        self.debug = debug
        self.headless = headless
        self.local_executable_path = LOCAL_CHROME_PATH

    async def validate_base_args(self):
        if not os.path.exists(self.account_file):
            raise RuntimeError(f"cookie文件不存在，请先完成头条号登录: {self.account_file}")
        if self.publish_strategy not in {TOUTIAO_PUBLISH_STRATEGY_IMMEDIATE,
                                         TOUTIAO_PUBLISH_STRATEGY_SCHEDULED}:
            raise ValueError(f"不支持的发布策略: {self.publish_strategy}")

        if self.publish_strategy == TOUTIAO_PUBLISH_STRATEGY_SCHEDULED:
            self.publish_date = self.validate_publish_date(self.publish_date)
        else:
            self.publish_date = 0

    async def open_upload_page(self, page: Page) -> None:
        """进发布页。

        头条的发布路由可以直接 goto（这点和视频号不同），但有两点要注意：
        1) cookie 失效时会被 302 到登录页，必须先识别，否则后面找输入框会一直等；
        2) 直接 goto 偶尔只拿到骨架（前端 hydration 没完成），此时退回首頁点「发布视频」
           做客户端跳转更可靠。
        """
        await page.goto(TOUTIAO_UPLOAD_URL, timeout=120000, wait_until="domcontentloaded")
        await page.wait_for_timeout(3000)
        if await _is_logged_out(page):
            raise RuntimeError("头条号 cookie 已失效（被跳转到登录页），请重新扫码登录后再发布")

        if await _first_visible_across_frames(page, ['input[type="file"]']):
            return

        toutiao_logger.info(_msg("🧍", "发布页没出现上传框，回首页点「发布视频」重试"))
        await page.goto(TOUTIAO_HOME_URL, timeout=120000, wait_until="domcontentloaded")
        await page.wait_for_timeout(2500)
        entry = await _first_visible(page, [
            'button:has-text("发布视频")',
            'a:has-text("发布视频")',
            'div:has-text("发布视频")',
        ])
        if entry is not None:
            try:
                await entry.click()
                await page.wait_for_timeout(4000)
            except Exception as exc:
                toutiao_logger.warning(_msg("😵", f"点「发布视频」失败：{exc}"))
        else:
            await page.goto(TOUTIAO_UPLOAD_URL, timeout=120000, wait_until="domcontentloaded")
            await page.wait_for_timeout(3000)

    async def upload_video_file(self, page: Page, file_path: str) -> None:
        """塞文件。优先直接给 input 设值，找不到就点上传区触发 file chooser。"""
        fi = await _first_visible_across_frames(page, ['input[type="file"]'])
        if fi is not None:
            await fi.set_input_files(file_path)
            return

        toutiao_logger.info(_msg("🧍", "没找到 file input，改用点击上传区触发文件选择"))
        trigger = await _first_visible(page, [
            'div:has-text("点击上传")',
            'div:has-text("拖拽")',
            'button:has-text("上传")',
        ])
        if trigger is None:
            await _dump_scene(page, "no_file_input")
            raise RuntimeError("头条发布页没有找到视频上传入口（页面可能改版或未加载完成）")

        async with page.expect_file_chooser(timeout=20000) as chooser_info:
            await trigger.click()
        chooser = await chooser_info.value
        await chooser.set_files(file_path)

    async def wait_for_upload_complete(self, page: Page,
                                       timeout: int = UPLOAD_TIMEOUT_SECONDS) -> None:
        """等上传落地。

        判定不看进度条百分比（头条的进度是 CSS 宽度、取不准确），而是看平台自己
        的文案：「上传成功 / 视频上传完成」出现，或者「上传中」消失且标题输入框已
        可编辑。

        关键教训（2026-12-11）：成功页会同时出现「重新上传」按钮（替换视频用），
        不能把它当失败信号，否则每次成功都会误判。只有明确的「上传失败」才算失败。
        """
        toutiao_logger.info(_msg("🏃", UPLOAD_SPIN_TEXT))
        deadline = time.time() + timeout

        while time.time() < deadline:
            text = await _page_text(page)
            state = classify_upload_text(text)

            if state == "done":
                toutiao_logger.success(_msg("🥳", UPLOAD_DONE_TEXT))
                return
            if state == "failed":
                await _dump_scene(page, "upload_failed")
                raise RuntimeError("头条提示上传失败，本次视频上传失败")

            title_box = await _first_visible(page, [
                'input[placeholder*="标题"]',
                'textarea[placeholder*="标题"]',
            ])
            if title_box is not None and state != "pending":
                toutiao_logger.success(_msg("🥳", UPLOAD_DONE_TEXT))
                return

            # 部分账号上传完成后会直接弹验证码/安全校验，等下去也不会自己好
            if "验证码" in text:
                await self.wait_for_verification(page)

            await page.wait_for_timeout(2000)

        await _dump_scene(page, "upload_timeout")
        raise TimeoutError(f"视频上传超过 {timeout // 60} 分钟仍未完成")

    async def wait_for_verification(self, page: Page, timeout_seconds: float = 240) -> None:
        """短信验证码回填：读工作台写的文件，读到就填、填完继续。

        工作台（publisher）把「等待验证码输入」当信号亮出输入框，并把码写进
        SAU_VERIFY_CODE_FILE，所以这句文案必须原样打印，否则前端不知道要弹框。
        """
        code_file = os.environ.get("SAU_VERIFY_CODE_FILE") or str(Path(BASE_DIR) / "verify_code_toutiao.txt")
        try:
            timeout_seconds = max(30, int(os.environ.get("SAU_SMS_WAIT_SECONDS") or timeout_seconds))
        except (TypeError, ValueError):
            pass

        code_input = await _first_visible(page, [
            'input[placeholder*="验证码"]',
            'input[placeholder*="短信"]',
        ])
        if code_input is None:
            return

        toutiao_logger.warning(_msg("⏳", f"等待验证码输入；请在发布详情页填入短信验证码（也可写入文件: {code_file}）"))
        deadline = time.time() + timeout_seconds
        code = ""
        while time.time() < deadline:
            code = _read_verify_code(code_file)
            if code:
                break
            await page.wait_for_timeout(2000)

        if not code:
            raise TimeoutError(f"{timeout_seconds} 秒内没有收到验证码，已中断")

        await code_input.fill(code)
        # 填完把文件删掉，避免下一次误用这一轮的旧码（与 publisher 的约定一致）
        try:
            os.remove(code_file)
        except OSError:
            pass

        confirm = await _first_visible(page, [
            'button:has-text("确定")',
            'button:has-text("确认")',
            'button:has-text("下一步")',
        ])
        if confirm is not None:
            await confirm.click()
        await page.wait_for_timeout(2000)

    async def fill_title(self, page: Page, title: str) -> None:
        """填标题。头条限制 2~30 字，超长会被前端截断后提交，等于标题被平台改写，
        所以本地先截断并留日志，让日志里的标题和平台上的标题一致。"""
        clean = re.sub(r"\s+", " ", (title or "").strip())
        if len(clean) > TOUTIAO_TITLE_LIMIT:
            toutiao_logger.warning(
                _msg("✂️", f"标题 {len(clean)} 字超过上限 {TOUTIAO_TITLE_LIMIT}，已截断"))
            clean = clean[:TOUTIAO_TITLE_LIMIT]
        if len(clean) < 2:
            raise ValueError(f"头条标题至少 2 字，当前：{clean!r}")

        box = await _first_visible(page, [
            'input[placeholder*="标题"]',
            'textarea[placeholder*="标题"]',
            'input[placeholder*="请输入"]',
        ])
        if box is None:
            await _dump_scene(page, "no_title_input")
            raise RuntimeError("没有找到标题输入框")
        await box.click()
        await box.fill(clean)
        self.filled_title = clean

    async def fill_description(self, page: Page, description: str) -> None:
        if not description:
            return
        text = description[:TOUTIAO_DESC_LIMIT]
        box = await _first_visible(page, [
            'textarea[placeholder*="简介"]',
            'textarea[placeholder*="描述"]',
            'div[contenteditable="true"]',
        ])
        if box is None:
            toutiao_logger.warning(_msg("⚠️", "没有找到简介输入框，跳过简介"))
            return

        # 简介框有 textarea 和 contenteditable 两种形态，fill() 只对表单控件生效
        try:
            tag_name = (await box.evaluate("el => el.tagName")) or ""
        except Exception:
            tag_name = "TEXTAREA"
        if tag_name.lower() == "div":
            await box.click()
            await box.type(text)
        else:
            await box.fill(text)

    async def fill_tags(self, page: Page, tags: list[str]) -> None:
        """标签在头条是「话题」输入：输入文字后回车生成一个 chip。

        没有这个话题输入框的账号（部分新号未开放）就跳过——把话题硬塞进简介会被
        平台当成普通文字，反而不利于推荐。
        """
        if not tags:
            return
        box = await _first_visible(page, [
            'input[placeholder*="话题"]',
            'input[placeholder*="标签"]',
        ])
        if box is None:
            # 新版话题框是「请输入」+ 右侧提示「还可以添加10个话题」，
            # placeholder 里没有「话题」二字，只能靠旁边文案定位。
            box = await _topic_input_by_label(page)
        if box is None:
            toutiao_logger.warning(_msg("⚠️", "没有找到话题/标签输入框，跳过标签"))
            return

        for tag in tags:
            tag = tag.strip()
            if not tag:
                continue
            try:
                await box.click()
                await box.type(tag)
                await page.wait_for_timeout(600)
                await page.keyboard.press("Enter")
                await page.wait_for_timeout(400)
            except Exception as exc:
                toutiao_logger.warning(_msg("⚠️", f"添加话题「{tag}」失败：{exc}"))

    async def set_thumbnail(self, page: Page, thumbnail_path: str | None) -> None:
        """设置封面。头条号封面为必填，页面是两级弹窗：

        点封面区的 `.fake-upload-trigger`（真正的可点击卡片）→ 弹 `.m-xigua-dialog`，
        默认「封面截取」tab → 切「本地上传」→ 弹窗里出现 image 的 file input
        （直接 set_input_files 即可，不用 filechooser）→ 进入图片编辑器，
        点 `button.btn-sure`「确定」→ 二次确认「完成后无法继续编辑」再点「确定」。

        踩坑记录：以前按文案「上传封面」找入口，命中的是外层文案容器
        （`div.video-form-item-control` / `div.trigger-tip`），点它不会弹窗，
        于是稳定卡在等 `.m-xigua-dialog` 15 秒后失败。入口必须认 class。
        """
        if not thumbnail_path:
            return
        toutiao_logger.info(_msg("🖼️", "准备设置封面"))

        entry = await _first_visible(page, [
            ".fake-upload-trigger",             # 新版封面区的真实触发卡片
            ".xigua-poster-editor",
            "button:has-text(\"更换封面\")",
            "button:has-text(\"上传封面\")",
        ])
        if entry is None:
            entry = await _shortest_container(page, "上传封面") or await _shortest_container(page, "更换封面")
        if entry is None:
            raise RuntimeError("封面设置失败，头条号封面设为必填：没有找到封面上传入口")

        await entry.click()
        dialog = page.locator(".m-xigua-dialog").first
        try:
            await dialog.wait_for(state="visible", timeout=20000)
        except Exception:
            await _dump_scene(page, "cover_dialog_missing")
            raise RuntimeError(
                "封面设置失败，头条号封面设为必填：点了封面区但没弹出封面弹窗"
                "（页面结构可能又变了，已存截图）")

        # 切到「本地上传」
        try:
            await dialog.get_by_text("本地上传", exact=True).first.click(timeout=8000)
        except Exception as exc:
            await _dump_scene(page, "cover_tab_failed")
            raise RuntimeError(f"封面设置失败：切不到「本地上传」tab（{type(exc).__name__}）")
        await page.wait_for_timeout(1500)

        # 弹窗内的隐藏 image input 直接塞图，比等 filechooser 稳
        handle = await page.query_selector(
            ".m-xigua-dialog input[type=file][accept*='image']") or await page.query_selector(
            ".m-xigua-dialog input[type=file]")
        if handle is not None:
            await handle.set_input_files(thumbnail_path)
        else:
            card = dialog.locator(".upload-thumb-trigger-card, .byte-upload-trigger").first
            try:
                async with page.expect_file_chooser(timeout=10000) as fc_info:
                    await card.click()
                chooser = await fc_info.value
                await chooser.set_files(thumbnail_path)
            except Exception:
                await _dump_scene(page, "cover_input_missing")
                raise RuntimeError("封面设置失败：找不到封面文件选择器")

        # 等图片编辑器就绪后再点「确定」。btn-sure 用 Playwright 嵌套定位器在该页面解析异常，
        # 统一用浏览器内 JS 查询并点击。
        # 注意：刚塞完图按钮上写的是「上传中」，此时点它没反应，必须等文案变回「确定」。
        #
        # 2026-12-11 新坑：头条封面编辑器新增「裁剪引导」——封面比例不符合 0.618 时
        # （常见于竖版素材），图片上出现裁剪框、中间多出一个「完成裁剪」按钮。实测 DOM：
        #   - 「完成裁剪」是 div.clip-btn（不是 button！按文案找 button 永远命不中），
        #     且必须点最内层 .clip-btn 本身，点外层 .base-content 容器无效。
        #   - 右下角「确定」是 button.btn-sure，靠 **class 里的 disabled** 禁用
        #     （b.disabled 属性恒为 false，不能用它判断）。裁剪未确认时 class 含
        #     "disabled"，点了没反应；点完 .clip-btn 约 1.5s 后 disabled 才消失。
        # 所以每轮先点 .clip-btn，等「确定」的 disabled class 消失后再点它。
        async def _click_clip_btn() -> bool:
            return await page.evaluate(
                """() => {
                    const el = document.querySelector('.m-xigua-dialog .clip-btn');
                    if (!el || !(el.offsetWidth || el.offsetHeight)) return false;
                    el.click();
                    return true;
                }"""
            )

        async def _sure_ready_and_click() -> bool:
            return await page.evaluate(
                """() => {
                    const b = document.querySelector('.m-xigua-dialog button.btn-sure');
                    if (!b) return false;
                    if ((b.innerText || '').trim() !== '确定') return false;
                    // 关键：看 class 里的 disabled，不看 b.disabled 属性
                    if (b.classList.contains('disabled') || b.disabled) return false;
                    b.click();
                    return true;
                }"""
            )

        clicked = False
        crop_handled = False
        for _ in range(30):
            await page.wait_for_timeout(1000)
            if not crop_handled:
                crop_handled = await _click_clip_btn()
                if crop_handled:
                    toutiao_logger.info(_msg("✂️", "封面进入裁剪模式，已点「完成裁剪」"))
                    await page.wait_for_timeout(1500)  # 等「确定」的 disabled 消失
            clicked = await _sure_ready_and_click()
            if clicked:
                break
        if not clicked:
            await _dump_scene(page, "cover_editor_missing")
            raise RuntimeError("封面设置失败：图片编辑器「确定」一直没就绪（可能图片还在上传或裁剪未确认）")

        # 二次确认：「完成后无法继续编辑，是否确定完成？」
        confirmed = False
        for _ in range(10):
            await page.wait_for_timeout(1000)
            confirmed = await page.evaluate(
                """() => {
                    const tips = [...document.querySelectorAll('div,span,p')].filter(
                        e => (e.offsetWidth || e.offsetHeight)
                             && /完成后无法继续编辑/.test(e.innerText || ''));
                    if (!tips.length) return false;
                    const btns = [...document.querySelectorAll('button')].filter(
                        b => (b.innerText || '').trim() === '确定'
                            && (b.offsetWidth || b.offsetHeight) && !b.disabled);
                    if (!btns.length) return false;
                    btns[btns.length - 1].click();
                    return true;
                }"""
            )
            if confirmed:
                break
        if not confirmed:
            toutiao_logger.warning(_msg("⚠️", "没有出现「完成后无法继续编辑」二次确认，继续走"))

        # 弹窗关闭才算成功（等足够久，别拿固定 sleep 赌动画时长）
        try:
            await dialog.wait_for(state="hidden", timeout=15000)
        except Exception:
            # 补救：裁剪后的二次确认/再裁剪可能延迟出现，再补点一轮
            # 「完成裁剪」→「确定」→ 二次确认，别急着判失败。
            toutiao_logger.warning(_msg("🔁", "封面弹窗未关闭，补点一轮「完成裁剪/确定」"))
            rescued = False
            for _ in range(6):
                await page.wait_for_timeout(1000)
                if await _click_clip_btn():
                    toutiao_logger.info(_msg("✂️", "补救：点「完成裁剪」"))
                    await page.wait_for_timeout(1200)
                if await _sure_ready_and_click():
                    rescued = True
                # 顺带处理可能出现的二次确认（「完成后无法继续编辑」弹窗里的确定）
                if await page.evaluate(
                    """() => {
                        const tips = [...document.querySelectorAll('div,span,p')].filter(
                            e => (e.offsetWidth || e.offsetHeight)
                                 && /完成后无法继续编辑/.test(e.innerText || ''));
                        if (!tips.length) return false;
                        const b = [...document.querySelectorAll('button')].filter(
                            x => (x.innerText || '').trim() === '确定'
                                 && (x.offsetWidth || x.offsetHeight) && !x.disabled);
                        if (!b.length) return false;
                        b[b.length - 1].click();
                        return true;
                    }"""
                ):
                    rescued = True
                try:
                    await dialog.wait_for(state="hidden", timeout=1500)
                    rescued = True
                    break
                except Exception:
                    pass
            if rescued:
                try:
                    await dialog.wait_for(state="hidden", timeout=8000)
                except Exception:
                    rescued = False
            if not rescued:
                await _dump_scene(page, "cover_dialog_stuck")
                raise RuntimeError("封面设置失败：封面弹窗没有正常关闭")
        toutiao_logger.success(_msg("🥳", "封面已经设置完成"))

    async def apply_original_claim(self, page: Page) -> None:
        """勾选「原创声明」开关。

        与视频号（tencent_uploader.apply_original_claim）保持同一策略：**有就勾上、
        没有就跳过**。头条的原创声明也只对开通了原创权益的账号渲染，没开通时页面上
        根本没有这个控件，所以找不到不是错误，不能因此中断发布。
        """
        label = await _first_visible(page, [
            'label:has-text("声明原创")',
            'label:has-text("原创")',
        ])
        if label is None:
            label = await _shortest_container(page, "声明原创")
        if label is None:
            toutiao_logger.info(_msg("🧍", "没有原创声明选项（账号可能未开通），跳过"))
            return

        try:
            await label.click()
            await page.wait_for_timeout(800)
            # 勾选后一般会弹「原创声明须知」，需要确认一次
            confirm = await _first_visible(page, [
                'div[class*="dialog"] button:has-text("确定")',
                'div[class*="dialog"] button:has-text("确认")',
                'button:has-text("我承诺")',
            ])
            if confirm is not None:
                await confirm.click()
                await page.wait_for_timeout(600)
            toutiao_logger.success(_msg("🥳", "已声明原创"))
        except Exception as exc:
            toutiao_logger.warning(_msg("⚠️", f"声明原创失败，按不声明继续: {exc}"))

    async def dismiss_guide(self, page: Page) -> None:
        """点掉发布页上的功能引导气泡（「我知道了」）。

        新版在「视频生成图文」旁边会弹一个蓝色气泡，正好盖住高级设置和话题区域，
        底下控件点不到；它不是报错，只是介绍，点掉就行。
        """
        closed = 0
        for _ in range(4):
            done = await page.evaluate(
                """() => {
                    const els = [...document.querySelectorAll('button,span,div,a')].filter(
                        e => (e.innerText || '').trim() === '我知道了'
                             && (e.offsetWidth || e.offsetHeight));
                    if (!els.length) return false;
                    els[els.length - 1].click();
                    return true;
                }"""
            )
            if not done:
                break
            closed += 1
            await page.wait_for_timeout(800)
        if closed:
            toutiao_logger.info(_msg("🧍", f"关掉功能引导气泡（{closed} 个）"))

    async def _sync_row(self, page: Page):
        """找到「同步到抖音」那一行本身（见 _shortest_container 的说明）。"""
        return await _shortest_container(page, "同步到抖音") or await _first_visible(
            page, ['label:has-text("同步到抖音")'])

    async def ensure_douyin_sync_off(self, page: Page) -> None:
        """强制关闭「内容同步 - 同步到抖音」。

        这是本平台最需要注意的地方：工作台本身就在发抖音，头条这边一旦把内容同步
        到抖音，同一条视频会在抖音出现两次，属于典型的重复发布。所以这里不容错：
        检测到它开着就关，关不掉直接失败。
        """
        container = await self._sync_row(page)
        if container is None:
            return  # 没绑定抖音号 / 没有该能力，属于正常情况

        checkbox = container.locator('input[type="checkbox"]').first
        if await checkbox.count():
            if await checkbox.is_checked():
                await checkbox.click()
                await page.wait_for_timeout(800)
                if await checkbox.is_checked():
                    raise RuntimeError("「同步到抖音」无法关闭，为避免抖音重复发布已中止")
            toutiao_logger.info(_msg("🧍", "「同步到抖音」已确认为关闭状态"))
            return

        # 自绘 switch（非原生 checkbox），只能按 class 判状态
        switch = container.locator('span[class*="switch"], div[class*="switch"]').first
        if not await switch.count():
            toutiao_logger.warning(_msg("⚠️", "看到了「同步到抖音」但没找到开关控件，请人工核对"))
            return

        class_name = (await switch.get_attribute("class")) or ""
        if any(word in class_name for word in ("checked", "active", "on")):
            await switch.click()
            await page.wait_for_timeout(800)
            class_name = (await switch.get_attribute("class")) or ""
            if any(word in class_name for word in ("checked", "active", "on")):
                raise RuntimeError("「同步到抖音」无法关闭，为避免抖音重复发布已中止")
        toutiao_logger.info(_msg("🧍", "「同步到抖音」已确认为关闭状态"))

    async def set_schedule_time(self, page: Page, publish_date: datetime) -> None:
        """定时发布。头条的日期控件支持手输，优先按文本输入，失败再退回点选。"""
        label = await _first_visible(page, ['label:has-text("定时发布")'])
        if label is None:
            label = await _shortest_container(page, "定时发布")
        if label is not None:
            try:
                await label.click()
                await page.wait_for_timeout(800)
            except Exception as exc:
                toutiao_logger.warning(_msg("⚠️", f"点「定时发布」失败：{exc}"))

        value = publish_date.strftime("%Y-%m-%d %H:%M")
        box = await _first_visible(page, [
            'input[placeholder*="时间"]',
            'input[placeholder*="日期"]',
            'input[placeholder*="请选择"]',
        ])
        if box is None:
            await _dump_scene(page, "no_schedule_input")
            raise RuntimeError("没有找到定时时间输入框")

        await box.click()
        await box.fill("")
        await box.type(value)
        await page.wait_for_timeout(600)
        await page.keyboard.press("Enter")
        await page.wait_for_timeout(1000)

        filled = (await box.input_value()) or ""
        if value[:10] not in filled:
            # 手输被控件吞掉时，直接给 Vue/React 的受控 input 派发原生事件
            try:
                await box.evaluate(
                    """(el, v) => {
                        const setter = Object.getOwnPropertyDescriptor(
                            window.HTMLInputElement.prototype, 'value').set;
                        setter.call(el, v);
                        el.dispatchEvent(new Event('input', {bubbles: true}));
                        el.dispatchEvent(new Event('change', {bubbles: true}));
                    }""",
                    value,
                )
                await page.wait_for_timeout(800)
            except Exception:
                pass

        toutiao_logger.info(_msg("🕒", f"定时发布时间：{value}"))

    async def submit_publish(self, page: Page) -> None:
        """提交并校验结果。

        头条的按钮点击成功不代表提交成功（表单校验没过时按钮点了也没反应、页面不报错），
        所以只认两类硬证据：① 跳转到作品管理页（新旧路径都认：/manage/ 与
        /xigua/content-manage-v2）；② 可见的成功消息（真实 toast 是「全部发表成功」）。
        首次发布还会弹「作品同步授权」（懂车帝/住小帮），按不额外授权的口径点「取消」。
        """
        button = None
        clicked_label = ""
        for text in ("预览并发布", "确认发布", "立即发布", "发布"):
            button = await _exact_button(page, text)
            if button is not None:
                clicked_label = text
                break

        if button is None:
            # 有时按钮在页面底部、被滚动容器裁掉，is_visible 判 false；
            # 兜底也只取精确「发布」，绝不退回 has-text（会命中「定时发布」）。
            button = page.locator(
                'button:text-is("发布"), div[role="button"]:text-is("发布")'
            ).last
            if not await button.count():
                await _dump_scene(page, "no_publish_button")
                raise RuntimeError("没有找到发布按钮")
            clicked_label = "发布"

        try:
            actual_label = (await button.inner_text()).strip()
        except Exception:
            actual_label = ""
        toutiao_logger.info(_msg("🧍", f"点击「{actual_label or clicked_label}」"))
        await button.click()

        deadline = time.time() + 180
        schedule_modal_recovered = False
        while time.time() < deadline:
            # 1) 关掉干扰弹窗：
            #    - 作品同步授权：不授权同步到懂车帝/住小帮
            #    - 定时发布弹窗：本次不是定时发布任务却弹了，就取消后重发一次
            dialogs = await _dismiss_publish_dialogs(page)
            if dialogs.get("cover_quality"):
                await _dump_scene(page, "cover_quality_blocked")
                raise RuntimeError(
                    "头条拦截发布：封面分辨率不足（竖版视频要求 ≥618×1000 的竖版封面）。"
                    "工作台已按视频画幅自动生成竖版封面，若仍出现说明封面是手动指定的横版图，"
                    "请换竖版高清封面后重发")
            if dialogs.get("schedule"):
                if schedule_modal_recovered:
                    await _dump_scene(page, "schedule_modal_keeps_showing")
                    raise RuntimeError("取消定时发布弹窗后再次弹出，未能提交发布")
                schedule_modal_recovered = True
                toutiao_logger.warning(_msg(
                    "⚠️", "出现「定时发布」弹窗（非定时发布任务），已取消并重新点击「发布」"))
                await page.wait_for_timeout(800)
                await button.click()
                continue

            url = page.url or ""
            # 2) 跳转作品管理：旧 /manage/ 与新 content-manage 都算硬证据
            if "/manage/" in url or "/content-manage" in url:
                toutiao_logger.success(_msg("🥳", "已跳转到作品管理，提交成功"))
                break

            # 3) 只认「看得见的消息」，不扫整页静态文本
            msgs = await page.evaluate(
                """() => {
                    const sels = ['.byte-message', '.byte-toast', '[class*="message-success"]',
                                  '[class*="message-error"]', '[class*="toast"]'];
                    const out = [];
                    for (const s of sels) {
                        document.querySelectorAll(s).forEach(el => {
                            if (el.offsetWidth || el.offsetHeight)
                                out.push((el.innerText || '').trim());
                        });
                    }
                    return [...new Set(out)];
                }"""
            )
            joined = " ".join(msgs)
            if any(w in joined for w in
                   ("全部发表成功", "发布成功", "发表成功", "提交成功", "已提交", "审核中")):
                toutiao_logger.success(_msg("🥳", f"页面提示：{joined}"))
                break
            if any(w in joined for w in ("发布失败", "提交失败", "驳回", "发表失败")):
                await _dump_scene(page, "publish_rejected")
                raise RuntimeError(f"头条页面提示发布失败：{joined}")
            await page.wait_for_timeout(2000)

        if time.time() >= deadline:
            await _dump_scene(page, "publish_unconfirmed")
            raise RuntimeError("发布后 3 分钟内没有看到成功标志，请到头条号后台人工核对")

        # 二次核对：作品管理里必须真有内容。页面说成功不算数，后台没东西就是没发出去。
        await self._verify_in_manage(page)

    async def _verify_in_manage(self, page: Page) -> None:
        """去作品管理核对「共 N 条」：后台是 0 条就说明这次发布没真正入库。

        新版管理页是 /xigua/content-manage-v2（旧 /manage/content/video 会被重定向），
        页面文案为「共 N 条内容」。
        """
        check = await page.context.new_page()
        try:
            await check.goto(
                "https://mp.toutiao.com/profile_v4/xigua/content-manage-v2",
                timeout=60000, wait_until="domcontentloaded")
            deadline = time.time() + 40
            while time.time() < deadline:
                # 新页面可能再弹一次授权框，同样取消
                await check.evaluate(
                    """() => {
                        const modals = [...document.querySelectorAll('.byte-modal-wrapper')]
                            .filter(m => m.offsetWidth || m.offsetHeight);
                        for (const m of modals) {
                            if (!(m.innerText || '').includes('作品同步授权')) continue;
                            const cancel = [...m.querySelectorAll('button')].find(
                                b => (b.innerText || '').trim() === '取消');
                            if (cancel) cancel.click();
                        }
                    }"""
                )
                text = await _page_text(check)
                matched = re.search(r"共\s*(\d+)\s*条", text)
                if matched:
                    count = int(matched.group(1))
                    if count == 0:
                        await _dump_scene(check, "manage_empty")
                        raise RuntimeError(
                            "点发布后作品管理仍是 0 条，内容没有真正发出去："
                            "常见原因是账号信息未完善/权益未解锁，或内容被直接驳回"
                        )
                    toutiao_logger.success(_msg("🥳", f"作品管理已有内容（共 {count} 条），发布确认"))
                    return
                await check.wait_for_timeout(2000)
            toutiao_logger.warning(_msg("⚠️", "作品管理条数没解析出来，跳过二次核对"))
        finally:
            await check.close()


class ToutiaoVideo(ToutiaoBaseUploader):
    def __init__(
        self,
        title,
        file_path,
        tags,
        publish_date: datetime | int,
        account_file,
        desc: str | None = None,
        thumbnail_path: str | None = None,
        original: bool = True,
        publish_strategy: str = TOUTIAO_PUBLISH_STRATEGY_IMMEDIATE,
        debug: bool = DEBUG_MODE,
        headless: bool = LOCAL_CHROME_HEADLESS,
    ):
        super().__init__(
            publish_date=publish_date,
            account_file=account_file,
            publish_strategy=publish_strategy,
            debug=debug,
            headless=headless,
        )
        self.title = title
        self.file_path = file_path
        self.tags = tags or []
        self.desc = desc or ""
        self.thumbnail_path = thumbnail_path
        self.original = original
        self.filled_title = ""

    async def validate_upload_args(self):
        await self.validate_base_args()
        if not self.title or not str(self.title).strip():
            raise ValueError("视频模式下，title 是必须的")
        self.file_path = str(self.validate_video_file(self.file_path))
        if self.thumbnail_path:
            self.thumbnail_path = str(self.validate_image_file(self.thumbnail_path))

    async def upload(self, playwright: Playwright) -> None:
        toutiao_logger.info(_msg("🧍", "小人先检查 cookie、视频文件和发布时间"))
        await self.validate_upload_args()
        toutiao_logger.info(_msg("🥳", "上传前检查通过"))

        browser = await launch_browser(playwright, headless=self.headless)
        context = await browser.new_context(storage_state=self.account_file)

        try:
            page = await context.new_page()
            try:
                await page.bring_to_front()  # 置前，避免有头标签被判后台而节流
            except Exception:
                pass

            await self.open_upload_page(page)
            await _ensure_publish_rights(page)
            toutiao_logger.info(_msg("🏃", f"小人开始搬运视频: {self.title}"))

            await self.upload_video_file(page, self.file_path)
            # 标题在等上传时就能填，早填早暴露「标题框不存在」这种改版问题
            await self.fill_title(page, self.title)
            await self.wait_for_upload_complete(page)

            await self.fill_description(page, self.desc)
            await self.dismiss_guide(page)
            await self.fill_tags(page, self.tags)
            await self.set_thumbnail(page, self.thumbnail_path)
            # 原创：有该权益的账号就勾上，没有就跳过（与视频号一致）
            if self.original:
                await self.apply_original_claim(page)
            else:
                toutiao_logger.info(_msg("🧍", "调用方要求不声明原创，保持平台默认（不勾选）"))

            # 必须在提交前确认：同步到抖音若开着，会和本工作台的抖音任务重复发布
            await self.dismiss_guide(page)
            await self.ensure_douyin_sync_off(page)

            if self.publish_strategy == TOUTIAO_PUBLISH_STRATEGY_SCHEDULED and self.publish_date != 0:
                await self.set_schedule_time(page, self.publish_date)

            await self.submit_publish(page)

            await context.storage_state(path=self.account_file)
            toutiao_logger.info(_msg("🥳", "cookie 更新完毕"))
        finally:
            await context.close()
            await browser.close()

    async def toutiao_upload_video(self):
        async with async_playwright() as playwright:
            await self.upload(playwright)

    async def main(self):
        await self.toutiao_upload_video()
