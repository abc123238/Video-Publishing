"""发布前的视频预处理：统一成浏览器能解码、且体积适合网页上传的 H.264。

背景：抖音/视频号等网页上传用的是 Chromium，而 **Chromium 不带 HEVC/H.265
解码器**。上传 HEVC 视频时，页面里根本解码不了，上传组件会一直报「上传失败→
重试」，直到超时中断。另外过大的源文件（实测 54MB 横版）在抖音网页端上传会中途
报「上传失败，重新上传」。所以发布前先探测编码/尺寸/体积，以下情况都用随包自带
的 ffmpeg 重编码：非 H.264、短边 <720、或体积超过放行阈值。

重编码时保持**原始画幅**（横版仍是横版、竖版仍是竖版，不再强行加黑边成竖版），把
短边缩放到 1080，用较高码率保证清晰，同时把体积压到上传安全的范围内——既解决
「画质糊」，也避免「大文件传不上去」。

已经是合格 H.264（短边 ≥720 且体积不超过放行阈值）的文件原样放行，不多花时间，
也不损失画质。

同一个任务可能同时在多个平台并行发布，它们共享同一个源文件；转码结果按源文件
名固定输出（<stem>_h264v2.mp4）并缓存，谁先到谁转一次，其余等它转完直接复用。
缓存名带 v2 版本号，可绕开旧版本留下的糊画质缓存。
"""
from __future__ import annotations

import re
import subprocess
import threading
from pathlib import Path

# 短边低于这个像素就认为"偏低"，顺手放大，避免糊成一片
MIN_SHORT_SIDE = 720
# 重编码后短边统一缩放到 1080（横版→1920×1080，竖版→1080×1920），保持原始画幅
_TARGET_SHORT_SIDE = 1080

# 体积红线演进：早期为躲「抖音上传超时」把所有视频压到约 2.5MB，结果竖版只剩
# 400–1200kbps，画质明显糊。确认「上传很慢」其实是系统代理异常造成的假象后放宽过
# 一档，但放宽到 60MB 又撞上另一个坑：实测 54MB 横版源文件在抖音网页端上传中途报
# 「上传失败，重新上传」。因此现在取折中——合格 H.264 且体积 ≤20MB 才原样放行；
# 超过则重编码到约 18MB（短边 1080、码率上限 6000kbps）。真实宣传片仅 1–2MB，照样
# 原样放行、零损失；只有真正的大文件才转码，转出来清晰又能稳定上传。
TARGET_MAX_BYTES = int(18 * 1024 * 1024)        # 需要转码时的目标体积上限
MAX_PASSTHROUGH_BYTES = int(20 * 1024 * 1024)   # 合格 H.264 不超过此体积就原样上传
_MIN_VIDEO_KBPS = 400               # 再低就糊了；长视频允许更低以保证传得完
_MAX_VIDEO_KBPS = 6000              # 短边 1080 的画质上限

# 同一个输出文件只允许一个线程在转，其余并行目标等它转完直接复用
_LOCK_GUARD = threading.Lock()
_LOCKS: dict[str, threading.Lock] = {}


class TranscodeError(RuntimeError):
    """转码失败。调用方应把该目标判为失败，而不是硬传一个浏览器解不了的源文件。"""


def ffmpeg_exe() -> str:
    """取随包自带的 ffmpeg 可执行文件路径（无需系统装 ffmpeg/ffprobe）。"""
    from imageio_ffmpeg import get_ffmpeg_exe

    exe = get_ffmpeg_exe()
    if not exe or not Path(exe).exists():
        raise TranscodeError("找不到内置 ffmpeg，无法转码")
    return exe


def normalized_path(src: str | Path) -> Path:
    """转码结果的固定输出路径（与源文件同目录，幂等，便于复用）。"""
    src = Path(src)
    return src.with_name(f"{src.stem}_h264v2.mp4")


def _probe(path: Path) -> dict:
    """用 `ffmpeg -i` 的输出解析编码与尺寸（没有 ffprobe 也能用）。"""
    proc = subprocess.run(
        [ffmpeg_exe(), "-hide_banner", "-i", str(path)],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    text = proc.stderr or ""
    vline = next((ln for ln in text.splitlines() if "Video:" in ln), "")
    codec_m = re.search(r"Video:\s*([a-zA-Z0-9_]+)", vline)
    size_m = re.search(r"(\d{2,5})x(\d{2,5})", vline)
    codec = codec_m.group(1).lower() if codec_m else ""
    width, height = (int(size_m.group(1)), int(size_m.group(2))) if size_m else (0, 0)

    duration = 0.0
    dur_m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", text)
    if dur_m:
        hh, mm, ss = int(dur_m.group(1)), int(dur_m.group(2)), float(dur_m.group(3))
        duration = hh * 3600 + mm * 60 + ss
    return {"codec": codec, "width": width, "height": height, "duration": duration}


def _target_kbps(duration: float) -> int:
    """按时长反算视频码率，把体积压在 TARGET_MAX_BYTES 以内（并夹在合理区间）。"""
    if duration <= 0:
        return _MAX_VIDEO_KBPS
    kbps = TARGET_MAX_BYTES * 8 / duration / 1000
    return int(max(_MIN_VIDEO_KBPS, min(_MAX_VIDEO_KBPS, kbps)))


def _needs_transcode(info: dict) -> bool:
    if info["codec"] != "h264":
        return True
    w, h = info["width"], info["height"]
    if not w or not h:
        return True
    return min(w, h) < MIN_SHORT_SIDE


def _filter_chain() -> str:
    """保持原始画幅，把短边等比缩放到 _TARGET_SHORT_SIDE（1080）。

    横版（iw≥ih）固定高=1080，竖版固定宽=1080，另一边用 -2 自动并按偶数对齐。
    这样横版仍输出 1920×1080、竖版仍输出 1080×1920，不强行加黑边；小视频也会被
    放大到 1080 短边（单纯 decrease 只会缩小，达不到提升清晰度的目的）。
    """
    scale = (f"scale=w='if(gte(iw,ih),-2,{_TARGET_SHORT_SIDE})'"
             f":h='if(gte(iw,ih),{_TARGET_SHORT_SIDE},-2)'")
    return ",".join([scale, "setsar=1"])


def _lock_for(dst: Path) -> threading.Lock:
    key = str(dst)
    with _LOCK_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = _LOCKS[key] = threading.Lock()
        return lock


def ensure_h264(src: str | Path, on_log=None) -> str:
    """返回一个可直接上传的视频路径（必要时转成 H.264 1080×1920）。

    on_log(msg) 可选，用于把转码进度写进任务详情，避免用户以为卡住了。
    """
    src = Path(src)
    if not src.exists():
        raise TranscodeError(f"视频文件不存在：{src}")

    info = _probe(src)
    too_big = src.stat().st_size > MAX_PASSTHROUGH_BYTES
    if not _needs_transcode(info) and not too_big:
        return str(src)

    dst = normalized_path(src)
    if dst.exists() and dst.stat().st_size > 0:
        return str(dst)                    # 并行目标已经转好了，直接复用

    with _lock_for(dst):
        if dst.exists() and dst.stat().st_size > 0:
            return str(dst)

        codec = info["codec"] or "未知"
        kbps = _target_kbps(info["duration"])
        if on_log:
            on_log(f"视频编码为 {codec}、尺寸 {info['width']}×{info['height']}"
                   f"（{info['duration']:.0f}s），正在转码为 H.264 短边 1080"
                   f"、约 {kbps} kbps…")

        tmp = dst.with_suffix(".part.mp4")
        argv = [
            ffmpeg_exe(), "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(src),
            "-vf", _filter_chain(),
            "-c:v", "libx264", "-preset", "faster",
            # CRF 保画质 + maxrate 封顶兜住体积：内容简单时 CRF 自动降码率，
            # 内容复杂时被 maxrate 限住，二者取小，保证文件不会再次膨胀。
            "-crf", "21", "-maxrate", f"{kbps}k", "-bufsize", f"{kbps * 2}k",
            "-pix_fmt", "yuv420p", "-profile:v", "high",
            "-c:a", "aac", "-ar", "44100", "-b:a", "96k", "-ac", "2",
            "-movflags", "+faststart",
            str(tmp),
        ]
        try:
            proc = subprocess.run(
                argv, capture_output=True, text=True,
                encoding="utf-8", errors="replace",
            )
        except Exception as exc:            # noqa: BLE001
            tmp.unlink(missing_ok=True)
            raise TranscodeError(f"转码进程启动失败：{exc}")

        if proc.returncode != 0 or not tmp.exists() or tmp.stat().st_size == 0:
            tail = (proc.stderr or "").strip()[-600:]
            tmp.unlink(missing_ok=True)
            raise TranscodeError(f"转码失败：{tail or ('退出码 ' + str(proc.returncode))}")
        tmp.replace(dst)

    if on_log:
        on_log(f"转码完成：{dst.name}")
    return str(dst)


# ---------- 封面：没上传就用视频首帧自动截一张 ----------
# 微博后台把封面设成必填，头条/快手/小红书虽为可选，但不给就只能吃平台默认
# 的第一帧。与其让用户每发一次都准备一张图，不如直接截首帧、按平台要求裁比例。
# 抖音/视频号不在其中：它们用 --thumbnail-portrait（3:4 竖版），不传时平台本来就用
# 首帧，硬塞一张裁成 3:4 的图反而可能变形。
COVER_RATIO = {
    "weibo": (16, 9),
    "toutiao": (16, 9),
    "kuaishou": (3, 4),
    "xiaohongshu": (3, 4),
}
# 头条对**竖版视频**的封面要求：后台会把封面按 0.618（宽/高）裁剪，
# 横版封面裁完只剩 445×720 之类，分辨率不足就弹「上传更清晰的封面」
# 拦截发布（点「取消」=放弃发布，代码不处理只会空等到超时）。所以竖版
# 视频要直接给一张 0.618 比例的竖版高清封面，长边放大到 1280（≈792×1280），
# 高于头条要求的 618×1000，避免被裁、避免弹窗。
TOUTIAO_PORTRAIT_COVER = (618, 1000)
_COVER_LONG_SIDE = 1280
_COVER_AT_SECONDS = 0.5     # 跳过开头的黑场/淡入


def _cover_ratio_for(src: str | Path, platform: str) -> tuple[int, int]:
    """封面比例：头条按视频画幅自适应（竖版视频给竖版封面），其余平台固定。"""
    w, h = COVER_RATIO.get(platform, (16, 9))
    if platform == "toutiao":
        try:
            info = _probe(Path(src))
            if info["height"] > info["width"] > 0:
                w, h = TOUTIAO_PORTRAIT_COVER
        except Exception:
            pass  # 探测失败就退回默认 16:9，不至于中断
    return w, h


def cover_path_for(src: str | Path, platform: str) -> Path:
    """自动封面的固定输出路径（与源文件同目录，幂等，便于复用）。"""
    src = Path(src)
    w, h = _cover_ratio_for(src, platform)
    return src.with_name(f"{src.stem}_cover_{w}x{h}.jpg")


def ensure_cover_for_video(src: str | Path, platform: str, cover_path: str | None) -> str | None:
    """重试旧任务时校准封面：头条竖版视频必须带「达标」的竖版高清封面。

    旧任务 database 里缓存的 cover_path 可能是修复前生成的横版 16:9 封面，
    或一张竖版但分辨率过低（实测 445×720）的图。两种都会触发头条的
    「上传更清晰的封面」拦截——后台红字明确要求 ≥618×1000。只判断"是不是
    竖版"不够，必须同时校验分辨率，否则低清竖版会被一直复用、反复失败。
    """
    if platform != "toutiao" or not cover_path or not Path(cover_path).exists():
        return cover_path
    need_w, need_h = TOUTIAO_PORTRAIT_COVER
    try:
        info = _probe(Path(src))
        if not (info["height"] > info["width"] > 0):
            return cover_path  # 横版视频维持原封面
        from PIL import Image
        with Image.open(cover_path) as im:
            cw, ch = im.size
        # 必须既是竖版、又要达到头条要求的最小分辨率，才算可复用
        if ch > cw and cw >= need_w and ch >= need_h:
            return cover_path
    except Exception:
        return cover_path  # 探测不了就别擅自换掉用户封面

    # 缓存路径若已存在同名但低清的旧封面，先清掉再截，避免 extract_cover 命中旧缓存
    target = cover_path_for(src, platform)
    try:
        from PIL import Image
        if target.exists():
            with Image.open(target) as im:
                tw, th = im.size
            if not (th > tw and tw >= need_w and th >= need_h):
                target.unlink(missing_ok=True)
    except Exception:
        pass
    return extract_cover(src, platform)


def extract_cover(src: str | Path, platform: str, on_log=None) -> str:
    """截视频首帧当封面，按平台比例居中裁切。返回图片路径。"""
    src = Path(src)
    if not src.exists():
        raise TranscodeError(f"视频文件不存在：{src}")
    dst = cover_path_for(src, platform)
    if dst.exists() and dst.stat().st_size > 0:
        return str(dst)

    w, h = _cover_ratio_for(src, platform)
    if w >= h:
        out_w, out_h = _COVER_LONG_SIDE, round(_COVER_LONG_SIDE * h / w / 2) * 2
    else:
        out_w, out_h = round(_COVER_LONG_SIDE * w / h / 2) * 2, _COVER_LONG_SIDE
    vf = (f"scale={out_w}:{out_h}:force_original_aspect_ratio=increase,"
          f"crop={out_w}:{out_h},setsar=1")

    argv = [
        ffmpeg_exe(), "-y", "-hide_banner", "-loglevel", "error",
        "-ss", str(_COVER_AT_SECONDS), "-i", str(src),
        "-frames:v", "1", "-vf", vf, "-q:v", "3", str(dst),
    ]
    try:
        proc = subprocess.run(argv, capture_output=True, text=True,
                              encoding="utf-8", errors="replace")
    except Exception as exc:                # noqa: BLE001
        raise TranscodeError(f"截取封面失败：{exc}")

    if proc.returncode != 0 or not dst.exists() or dst.stat().st_size == 0:
        tail = (proc.stderr or "").strip()[-300:]
        dst.unlink(missing_ok=True)
        # 有些视频 0.5s 处没有可解码帧，退回从 0 秒取
        argv[argv.index("-ss") + 1] = "0"
        try:
            proc = subprocess.run(argv, capture_output=True, text=True,
                                  encoding="utf-8", errors="replace")
        except Exception as exc:            # noqa: BLE001
            raise TranscodeError(f"截取封面失败：{exc}")
        if proc.returncode != 0 or not dst.exists() or dst.stat().st_size == 0:
            dst.unlink(missing_ok=True)
            raise TranscodeError(f"截取封面失败：{tail or ('退出码 ' + str(proc.returncode))}")

    if on_log:
        on_log(f"未上传封面，已用视频首帧自动生成封面（{out_w}×{out_h}）：{dst.name}")
    return str(dst)

