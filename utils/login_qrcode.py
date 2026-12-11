# -*- coding: utf-8 -*-
from datetime import datetime
import base64
from pathlib import Path
import sys
import time

import cv2
import numpy as np
import segno


def build_login_qrcode_path(account_file: str, suffix: str = "login_qrcode") -> Path:
    account_path = Path(account_file)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return account_path.with_name(f"{account_path.stem}_{suffix}_{timestamp}.png")


def save_data_url_image(data_url: str, output_path: Path) -> Path:
    if not data_url.startswith("data:image/"):
        raise ValueError("二维码地址不是 data:image 格式")

    header, encoded = data_url.split(",", 1)
    if ";base64" not in header:
        raise ValueError("二维码图片不是 base64 编码")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(base64.b64decode(encoded))
    return output_path


def remove_qrcode_file(qrcode_path: Path | None) -> bool:
    if qrcode_path and qrcode_path.exists():
        qrcode_path.unlink()
        return True
    return False


async def qr_canvas_data_url(locator) -> str:
    """直接把二维码元素的像素转成 data URL，不走截图。

    截图（无论 page.screenshot 还是 locator.screenshot）在部分登录页会卡在
    「waiting for fonts to load」——头条登录页字体请求挂住不结束，实测 clip 截图
    要等十几秒才超时。二维码本身是 canvas 或 data:image 的 img 时，一条 eval 就能
    在百毫秒内拿到同样的像素。返回空串表示这条路走不通，调用方再用截图兜底。
    """
    try:
        return await locator.evaluate(
            """async e => {
                const tag = e.tagName.toLowerCase();
                const bigEnough = (w, h) => w >= 60 && h >= 60;
                if (tag === 'canvas') {
                    return bigEnough(e.width, e.height) ? e.toDataURL('image/png') : '';
                }
                if (tag === 'img') {
                    const src = e.getAttribute('src') || '';
                    if (src.startsWith('data:image') && bigEnough(e.naturalWidth, e.naturalHeight)) {
                        return src;
                    }
                    if (bigEnough(e.naturalWidth, e.naturalHeight)) {
                        const c = document.createElement('canvas');
                        c.width = e.naturalWidth;
                        c.height = e.naturalHeight;
                        c.getContext('2d').drawImage(e, 0, 0);
                        try { return c.toDataURL('image/png'); } catch (err) { return ''; }
                    }
                }
                return '';
            }"""
        )
    except Exception:
        return ""


async def qr_screenshot_png(page, locator, timeout_ms: int = 6000) -> bytes | None:
    """按元素坐标裁整页截图，拿二维码像素。

    不用 locator.screenshot()：元素截图会先等元素「稳定」（连续两帧边界框不变），而
    登录页的二维码容器几乎都带呼吸/脉冲动画，实测头条要等 12 秒才肯截。整页截图 +
    clip 不做稳定性检查，通常 100~300 毫秒就回来。
    """
    try:
        box = await locator.bounding_box()
    except Exception:
        return None
    if not box or box["width"] < 40 or box["height"] < 40:
        return None

    clip = {
        "x": max(float(box["x"]), 0.0),
        "y": max(float(box["y"]), 0.0),
        "width": float(box["width"]),
        "height": float(box["height"]),
    }
    try:
        return await page.screenshot(clip=clip, timeout=timeout_ms, animations="allow")
    except Exception:
        # 元素在视口外或 clip 越界时退回元素截图（慢，但能出图）
        try:
            return await locator.screenshot(timeout=timeout_ms, animations="allow")
        except Exception:
            return None


async def qr_png_bytes(page, locator) -> bytes | None:
    """取二维码像素：先直接读 canvas/data:image（毫秒级），拿不到再截图兜底。

    截图在部分登录页会卡在「waiting for fonts to load」，头条页实测十几秒；能直接
    读像素就不要截图。各平台的二维码无一例外都是 canvas 或 img，所以这条快路命中率很高。
    """
    data_url = await qr_canvas_data_url(locator)
    if data_url:
        try:
            png = base64.b64decode(data_url.partition(",")[2])
            if png:
                return png
        except Exception:
            pass
    if page is None:
        try:
            return await locator.screenshot()
        except Exception:
            return None
    return await qr_screenshot_png(page, locator)


async def element_screenshot_data_url(locator) -> str:
    """把二维码元素截图为 data URL。

    用于 <img> 的 src 不是内联 data:image（相对地址/跨域被盗链/canvas 渲染）的场景：
    直接截元素拿到真实可扫的像素，不依赖原图地址能否被前端加载，保证网页端一定能显示。

    先试直接读像素（canvas / data:image），只有这条路不通才真截图——截图会等字体加载，
    部分登录页（头条）会卡十几秒。
    """
    cached_url = await qr_canvas_data_url(locator)
    if cached_url:
        return cached_url
    png = await locator.screenshot()
    return "data:image/png;base64," + base64.b64encode(png).decode()


def file_to_data_url(qrcode_path: Path | str) -> str:
    """把已经落盘的二维码图片读成 data URL。

    微博的上游实现原先返回 image_data_url=""，只在终端打印或给出文件路径，
    网页弹层拿不到图就会判定「截不到二维码」而退回可见窗口。这里补上编码，让两者
    也能像抖音/视频号那样在网页里直接扫码。
    """
    try:
        raw = Path(qrcode_path).read_bytes()
    except OSError:
        return ""
    if not raw:
        return ""
    # 极少数情况会存成 jpg（页面截图兜底），按魔数判一下，避免浏览器不认
    mime = "image/jpeg" if raw[:3] == b"\xff\xd8\xff" else "image/png"
    return f"data:{mime};base64," + base64.b64encode(raw).decode()


async def wait_for_qr_element(page, selectors, timeout_ms: int = 12000, interval_ms: int = 250):
    """轮询等待二维码元素出现，一出现就返回 locator（超时返回 None）。

    各平台原先用固定 `wait_for_timeout(3~5s)` 等二维码渲染：网络慢时其实没渲染完，
    网络快时纯属白等。改成「出现即返回」后，首屏出码时间通常能从 10s+ 压到 2~3s，
    这也是微信扫码登录那种「一点就出码」的观感来源。
    """
    deadline = time.monotonic() + timeout_ms / 1000
    while time.monotonic() < deadline:
        for selector in selectors:
            try:
                locator = page.locator(selector).first
                if await locator.count() and await locator.is_visible():
                    return locator
            except Exception:
                continue
        await page.wait_for_timeout(interval_ms)
    return None


def decode_qrcode_from_path(qrcode_path: Path) -> str | None:
    # Windows 下 cv2.imread 对中文路径不稳定，优先走 numpy+imdecode
    image = None
    try:
        data = np.fromfile(str(qrcode_path), dtype=np.uint8)
        if data.size > 0:
            image = cv2.imdecode(data, cv2.IMREAD_COLOR)
    except Exception:
        image = None
    if image is None:
        image = cv2.imread(str(qrcode_path))
    if image is None:
        return None

    detector = cv2.QRCodeDetector()
    qrcode_content, _, _ = detector.detectAndDecode(image)
    return qrcode_content or None


def _print_ascii_qrcode(qrcode) -> None:
    border = 1
    rows = list(qrcode.matrix)
    empty_line = "  " * (len(rows[0]) + border * 2)
    print(empty_line)
    for row in rows:
        line = ["  "] * border
        line.extend("##" if cell else "  " for cell in row)
        line.extend(["  "] * border)
        print("".join(line))
    print(empty_line)


def print_terminal_qrcode(
    qrcode_content: str,
    qrcode_path: Path,
    app_name: str,
    compact: bool = True,
    border: int = 0,
) -> None:
    print()
    print(f"请使用{app_name}扫描下方二维码登录：")
    qrcode = segno.make(qrcode_content, error="L", boost_error=False)
    try:
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8")
        qrcode.terminal(compact=compact, border=border)
    except (UnicodeEncodeError, OSError):
        print("当前终端不支持 Unicode 二维码字符，已切换为 ASCII 打印：")
        _print_ascii_qrcode(qrcode)
    print("在 Windows 下建议使用 Windows Terminal（支持 UTF-8，可完整显示二维码）")
    print(f"否则请打开 {qrcode_path} 扫码")
    print()
