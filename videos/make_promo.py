"""生成 15 秒竖版宣传视频测试素材（1080x1920 / 30fps / H.264 + AAC）。

用法：
    .venv/Scripts/python.exe videos/make_promo.py
    .venv/Scripts/python.exe videos/make_promo.py --out videos/promo_15s_vertical.mp4

内容为占位文案，仅用于跑通发布链路，正式使用请替换文案与素材。
"""

from __future__ import annotations

import argparse
import math
import subprocess
import sys
import wave
from functools import lru_cache
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont

W, H = 1080, 1920
FPS = 30
DUR = 15.0
N = int(FPS * DUR)

FONT_DIR = Path("C:/Windows/Fonts")
FONT_BOLD = FONT_DIR / "msyhbd.ttc"
FONT_REG = FONT_DIR / "msyh.ttc"

# 配色
C_WHITE = (245, 249, 255)
C_MUTED = (150, 172, 200)
C_CYAN = (53, 224, 208)
C_BLUE = (74, 139, 255)
C_WARM = (255, 180, 84)


@lru_cache(maxsize=64)
def font(path: Path, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(path), size, index=0)


def ease_out(t: float) -> float:
    t = max(0.0, min(1.0, t))
    return 1 - (1 - t) ** 3


def ease_in_out(t: float) -> float:
    t = max(0.0, min(1.0, t))
    return t * t * (3 - 2 * t)


def seg_local(t: float, start: float, dur: float) -> float:
    """返回片段内的归一化进度 0~1。"""
    return max(0.0, min(1.0, (t - start) / dur))


# ---------------------------------------------------------------- 背景层

def build_base() -> np.ndarray:
    """深蓝渐变 + 暗角，预烘焙成 float32，避免逐帧重复计算。"""
    ys = np.linspace(0, 1, H, dtype=np.float32)[:, None]
    xs = np.linspace(0, 1, W, dtype=np.float32)[None, :]

    # 三段竖向渐变：近黑 -> 深蓝 -> 更深的青蓝
    stops = [
        (0.00, (7, 12, 34)),
        (0.42, (13, 38, 74)),
        (0.72, (10, 30, 62)),
        (1.00, (4, 10, 26)),
    ]
    base = np.zeros((H, W, 3), dtype=np.float32)
    yflat = ys[:, 0]
    for i in range(len(stops) - 1):
        p0, c0 = stops[i]
        p1, c1 = stops[i + 1]
        m = (yflat >= p0) & (yflat <= p1)
        if not m.any():
            continue
        k = ((yflat[m] - p0) / (p1 - p0))[:, None]
        for ch in range(3):
            base[m, :, ch] = c0[ch] + (c1[ch] - c0[ch]) * k

    # 左上方向的柔光
    sheen = np.exp(-(((xs - 0.22) ** 2) / (2 * 0.30 ** 2))) * 26
    base += sheen[..., None] * np.array([0.5, 0.8, 1.0], dtype=np.float32)

    # 暗角
    r = np.sqrt(((xs - 0.5) * 1.15) ** 2 + ((ys - 0.5) * 0.85) ** 2) / 0.72
    vig = np.clip(1.0 - 0.55 * (r ** 1.6), 0.30, 1.0)
    base *= vig[..., None]
    return base


def glow_layer(lw: int, lh: int, t: float) -> np.ndarray:
    """低分辨率计算两团缓慢游走的光，之后放大叠加。"""
    ys = np.linspace(0, 1, lh, dtype=np.float32)[:, None]
    xs = np.linspace(0, 1, lw, dtype=np.float32)[None, :]
    out = np.zeros((lh, lw, 3), dtype=np.float32)

    blobs = [
        (0.5 + 0.34 * math.sin(t * 0.42), 0.26 + 0.10 * math.sin(t * 0.63 + 1.1),
         0.0105, C_CYAN, 150.0),
        (0.5 - 0.30 * math.sin(t * 0.31 + 0.7), 0.74 + 0.08 * math.sin(t * 0.51),
         0.0125, C_BLUE, 130.0),
        (0.5 + 0.12 * math.sin(t * 0.23 + 2.2), 0.50 + 0.30 * math.sin(t * 0.37),
         0.0080, C_WARM, 55.0),
    ]
    for cx, cy, sig, color, amp in blobs:
        g = np.exp(-(((xs - cx) ** 2 + (ys - cy) ** 2) / (2 * sig ** 2)))
        out += (g * amp)[..., None] * np.array(color, dtype=np.float32) / 255.0
    return out


# ---------------------------------------------------------------- 文字工具

def text_at(draw: ImageDraw.ImageDraw, cx: int, y: int, s: str, f: ImageFont.FreeTypeFont,
            fill, alpha: float, shadow: bool = True) -> None:
    """以 cx 居中、y 为顶部绘制文字，alpha 为 0~1。"""
    if alpha <= 0.003:
        return
    a = int(round(255 * max(0.0, min(1.0, alpha))))
    l, t_, r, b = draw.textbbox((0, 0), s, font=f)
    x = cx - (r - l) / 2 - l
    if shadow:
        draw.text((x + 2, y + 3), s, font=f, fill=(0, 0, 0, int(a * 0.45)))
    draw.text((x, y), s, font=f, fill=fill + (a,))


def rounded(draw: ImageDraw.ImageDraw, box, radius: int, fill, alpha: float) -> None:
    if alpha <= 0.003:
        return
    a = int(round(255 * max(0.0, min(1.0, alpha))))
    draw.rounded_rectangle(box, radius=radius, fill=fill + (a,))


def veil(d: ImageDraw.ImageDraw, amount: float) -> None:
    """整屏淡到背景色，用于分镜之间过渡。"""
    if amount <= 0.003:
        return
    d.rectangle([0, 0, W, H], fill=(4, 10, 26, int(round(255 * min(1.0, amount) * 0.98))))


def pill_text(draw: ImageDraw.ImageDraw, cx: int, y: int, s: str, f: ImageFont.FreeTypeFont,
              fg, alpha: float, pad_x: int = 34, pad_y: int = 18) -> None:
    if alpha <= 0.003:
        return
    l, t_, r, b = draw.textbbox((0, 0), s, font=f)
    tw, th = r - l, b - t_
    x0 = cx - tw / 2 - pad_x
    x1 = cx + tw / 2 + pad_x
    rounded(draw, (x0, y, x1, y + th + pad_y * 2), (th + pad_y * 2) // 2,
            (255, 255, 255), alpha * 0.10)
    a = int(round(255 * alpha))
    draw.text((cx - tw / 2 - l, y + pad_y - t_), s, font=f, fill=fg + (a,))


# ---------------------------------------------------------------- 分镜

def draw_scene1(d: ImageDraw.ImageDraw, t: float) -> None:
    """0.0–4.2s：主标题 + 副标题 + 装饰线"""
    p = seg_local(t, 0.15, 1.1)
    if p <= 0:
        return
    e = ease_out(p)

    text_at(d, W // 2, 660 - int(28 * (1 - e)), "2026 · 品牌宣传", font(FONT_REG, 34),
            C_CYAN, e * 0.95)

    tp = ease_out(seg_local(t, 0.35, 1.2))
    text_at(d, W // 2, 730 - int(46 * (1 - tp)), "春季新品发布", font(FONT_BOLD, 104),
            C_WHITE, tp)

    lp = ease_out(seg_local(t, 0.95, 0.9))
    if lp > 0:
        half = int(150 * lp)
        d.line([(W // 2 - half, 900), (W // 2 + half, 900)],
               fill=C_CYAN + (int(220 * lp),), width=4)

    sp = ease_out(seg_local(t, 1.15, 1.0))
    text_at(d, W // 2, 950, "15 秒竖版 · 内部发布测试素材", font(FONT_REG, 38),
            C_MUTED, sp * 0.95)

    # 淡出
    fade = 1 - ease_in_out(seg_local(t, 3.55, 0.65))
    veil(d, 1 - fade)


def draw_scene2(d: ImageDraw.ImageDraw, t: float) -> None:
    """4.2–9.0s：三条规格说明逐条滑入"""
    p = seg_local(t, 4.25, 0.8)
    if p <= 0:
        return
    e = ease_out(p)

    d.text((140, 700 - int(24 * (1 - e))), "本片规格", font=font(FONT_REG, 32),
           fill=C_CYAN + (int(255 * e * 0.9),))
    d.line([(140, 760 - int(24 * (1 - e))), (140 + int(52 * e), 760 - int(24 * (1 - e)))],
           fill=C_CYAN + (int(200 * e),), width=3)

    rows = [
        ("1080 × 1920", "竖版 9:16，短视频平台首选"),
        ("H.264 · 30fps", "AAC 音频，全平台兼容"),
        ("15 秒", "适配完播率与信息密度"),
    ]
    for i, (k, v) in enumerate(rows):
        rp = ease_out(seg_local(t, 4.55 + i * 0.42, 0.85))
        if rp <= 0:
            continue
        y = 800 + i * 190 - int(36 * (1 - rp))
        slide = int(38 * (1 - rp))
        a = rp

        rounded(d, (108 - slide, y - 6, 116 - slide, y + 92),
                4, C_CYAN, a * 0.9)

        l, t_, r, b = d.textbbox((0, 0), k, font=font(FONT_BOLD, 62))
        d.text((140 - slide, y), k, font=font(FONT_BOLD, 62), fill=C_WHITE + (int(255 * a),))
        d.text((140 - slide, y + 78), v, font=font(FONT_REG, 34), fill=C_MUTED + (int(255 * a),))

    fade = 1 - ease_in_out(seg_local(t, 8.35, 0.6))
    veil(d, 1 - fade)


def draw_scene3(d: ImageDraw.ImageDraw, t: float) -> None:
    """9.0–12.4s：主张句"""
    p = ease_out(seg_local(t, 9.05, 0.9))
    if p <= 0:
        return
    text_at(d, W // 2, 800 - int(40 * (1 - p)), "一条素材", font(FONT_BOLD, 96), C_WHITE, p)
    p2 = ease_out(seg_local(t, 9.4, 0.9))
    text_at(d, W // 2, 930 - int(40 * (1 - p2)), "跑通整条链路", font(FONT_BOLD, 96), C_CYAN, p2)

    p3 = ease_out(seg_local(t, 9.95, 0.9))
    text_at(d, W // 2, 1090, "提交 → 审核 → 发布 → 回执留痕", font(FONT_REG, 38), C_MUTED, p3 * 0.95)

    fade = 1 - ease_in_out(seg_local(t, 11.85, 0.6))
    veil(d, 1 - fade)


def draw_scene4(d: ImageDraw.ImageDraw, t: float) -> None:
    """12.4–15.0s：尾板"""
    p = ease_out(seg_local(t, 12.5, 0.9))
    if p <= 0:
        return
    text_at(d, W // 2, 760, "INTERNAL  PREVIEW", font(FONT_REG, 30), C_CYAN, p * 0.9)

    p2 = ease_out(seg_local(t, 12.75, 1.0))
    text_at(d, W // 2, 830 - int(30 * (1 - p2)), "SAU 内部发布工作台", font(FONT_BOLD, 76),
            C_WHITE, p2)

    p3 = ease_out(seg_local(t, 13.15, 0.9))
    pill_text(d, W // 2, 980, "15s  ·  9:16  ·  H.264", font(FONT_REG, 36), C_WHITE, p3)

    p4 = ease_out(seg_local(t, 13.5, 0.9))
    text_at(d, W // 2, 1120, "测试素材，正式发布请替换为实际内容", font(FONT_REG, 32),
            C_MUTED, p4 * 0.9)


# ---------------------------------------------------------------- 音频

def make_audio(path: Path) -> None:
    """低音量环境垫音，避免平台因缺音轨报错。"""
    sr = 44100
    n = int(sr * DUR)
    t = np.arange(n, dtype=np.float32) / sr

    tone = (0.55 * np.sin(2 * np.pi * 220.0 * t)
            + 0.35 * np.sin(2 * np.pi * 277.18 * t)
            + 0.30 * np.sin(2 * np.pi * 329.63 * t)
            + 0.18 * np.sin(2 * np.pi * 440.0 * t))
    trem = 0.85 + 0.15 * np.sin(2 * np.pi * 0.18 * t)
    env = np.ones_like(t)
    fi, fo = int(sr * 1.0), int(sr * 1.8)
    env[:fi] = np.linspace(0, 1, fi)
    env[-fo:] = np.linspace(1, 0, fo)
    sig = tone * trem * env * 0.055

    pcm = np.clip(sig, -1, 1)
    stereo = np.stack([pcm, pcm], axis=1)
    data = (stereo * 32767).astype("<i2")

    with wave.open(str(path), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(data.tobytes())


# ---------------------------------------------------------------- 主流程

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="videos/promo_15s_vertical.mp4")
    ap.add_argument("--crf", type=int, default=20)
    args = ap.parse_args()

    import imageio_ffmpeg

    out = Path(args.out).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    wav = out.with_suffix(".wav")

    print("[1/4] 预制背景与字体…")
    base = build_base()
    lw, lh = 216, 384
    font(FONT_BOLD, 24)  # 提前触发字体加载，失败时立刻报错

    make_audio(wav)

    print(f"[2/4] 逐帧渲染 {N} 帧…")
    ff = imageio_ffmpeg.get_ffmpeg_exe()
    cmd = [
        ff, "-y", "-hide_banner", "-loglevel", "error",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", str(FPS), "-i", "-",
        "-i", str(wav),
        "-c:v", "libx264", "-preset", "veryfast", "-crf", str(args.crf),
        "-pix_fmt", "yuv420p", "-profile:v", "high", "-level", "4.1",
        "-g", str(FPS * 2), "-movflags", "+faststart",
        "-c:a", "aac", "-b:a", "128k", "-ar", "44100",
        "-shortest", str(out),
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    assert proc.stdin is not None

    for i in range(N):
        t = i / FPS
        small = glow_layer(lw, lh, t)
        up = np.asarray(
            Image.fromarray(np.clip(small, 0, 255).astype(np.uint8)).resize((W, H), Image.BILINEAR),
            dtype=np.float32,
        )
        frame = np.clip(base + up, 0, 255).astype(np.uint8)
        img = Image.fromarray(frame, "RGB")
        overlay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        d = ImageDraw.Draw(overlay)

        draw_scene1(d, t)
        draw_scene2(d, t)
        draw_scene3(d, t)
        draw_scene4(d, t)

        img = Image.alpha_composite(img.convert("RGBA"), overlay).convert("RGB")
        proc.stdin.write(img.tobytes())

        if i % 60 == 0:
            print(f"    {i}/{N}  帧")

    proc.stdin.close()
    code = proc.wait()
    if code != 0:
        print(f"[错误] ffmpeg 退出码 {code}", file=sys.stderr)
        return code

    wav.unlink(missing_ok=True)
    size = out.stat().st_size
    print(f"[3/4] 已写出 {out}")
    print(f"[4/4] 大小 {size / 1024 / 1024:.2f} MB · {W}x{H} · {DUR:.0f}s · {FPS}fps")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
