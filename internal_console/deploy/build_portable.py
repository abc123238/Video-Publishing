"""构建 Windows 便携包：解压即用的「个人单机版」。

在仓库根目录用构建机的 Python 跑一次（需要 uv 在 PATH）：
    .venv\\Scripts\\python.exe -X utf8 internal_console\\deploy\\build_portable.py

产物：
    dist\\<包名>\\        解压即用的目录（可整体拷贝到任意 Windows）
    视频发布工作台.zip     上面目录的压缩包（--no-zip 跳过）

打包要点：
- 用 python.org 的嵌入式 Python（embeddable），它没有 .venv 的绝对路径问题，整目录可搬；
  但 embeddable 处于隔离模式，`PYTHONPATH` 会被忽略，所以必须把包根与 site-packages
  写进 `python3xx._pth`，否则 -m 启动和第三方依赖都导入不到。
- 依赖用 `uv pip install --target` 装成扁平目录，原生 wheel（opencv/numpy/greenlet/lxml）
  由 `--python` 指向包内解释器、按 cp312-win_amd64 选取，与运行时一致。
- Chromium 走 PLAYWRIGHT_BROWSERS_PATH，biliup 走 SAU_BILIUP_BINARY，均在启动器里设定。
- 启动器提供原生「启动工作台.exe / 停止工作台.exe」（用 MinGW gcc 编译，仅做进程拉起与
  环境变量设置，主程序仍在包内 runtime\\python 里跑）；VBS/BAT 作为兜底保留。
- 不打包 cookies（跨机复制易触发风控），不打包 data（首次启动自动建库）。
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DIST_ROOT = ROOT / "dist"
PKG_NAME = "视频发布工作台"

# 顶层不随包分发的目录（cookies 会另外建空目录）
EXCLUDE_TOP_DIRS = {".git", ".venv", ".workbuddy", ".github", "logs", "videos",
                    "node_modules", "__pycache__", "dist", "cookies"}
# 逐层忽略的目录名
EXCLUDE_ANY_DIRS = {"__pycache__", ".git"}
# 相对仓库根、需剔除的具体路径
EXCLUDE_REL = {
    Path("internal_console") / "data",
    # 本地内网穿透/组网工具的安装包（cloudflared 53MB + tailscale 37MB），
    # 仅供开发期调试，运行期代码从不引用，不该随个人单机版分发
    Path("internal_console") / "tools",
    Path("internal_console") / "deploy" / "__pycache__",
    Path("social_auto_upload.egg-info"),
}
EXCLUDE_SUFFIX = {".mp4", ".mov", ".m4v", ".avi", ".mkv", ".flv", ".webm",
                  ".zip", ".pyc", ".log"}

DEFAULT_EMBED = "3.12.10"   # python.org 当前提供的最新 3.12 嵌入式包（与 3.12.12 同 ABI）


def log(msg: str) -> None:
    print(msg, flush=True)


def _ignore(dirpath: str, names: list[str]) -> set[str]:
    ignored: set[str] = set()
    for n in names:
        p = Path(dirpath) / n
        if n in EXCLUDE_ANY_DIRS:
            ignored.add(n)
            continue
        try:
            rel = p.relative_to(ROOT)
        except ValueError:
            rel = None
        if rel is not None and rel in EXCLUDE_REL:
            ignored.add(n)
            continue
        if p.is_dir() and n in EXCLUDE_TOP_DIRS:
            ignored.add(n)
            continue
        if p.suffix.lower() in EXCLUDE_SUFFIX:
            ignored.add(n)
    return ignored


def copy_source(dst: Path) -> None:
    log(f"[1/7] 复制源码 → {dst}")
    dst.mkdir(parents=True, exist_ok=True)
    for item in ROOT.iterdir():
        if item.name == "dist":
            continue
        if item.is_dir():
            if item.name in EXCLUDE_TOP_DIRS:
                continue
            shutil.copytree(item, dst / item.name, dirs_exist_ok=True, ignore=_ignore)
        else:
            if item.suffix.lower() in EXCLUDE_SUFFIX or item.name.startswith("verify_code_"):
                continue
            shutil.copy2(item, dst / item.name)


def setup_python(dst: Path, version: str) -> None:
    py_dir = dst / "runtime" / "python"
    py_dir.mkdir(parents=True, exist_ok=True)
    pth = next(py_dir.glob("python3*._pth"), None)
    if (py_dir / "python.exe").exists() and pth is not None:
        log(f"[2/7] 复用已有嵌入式 Python → {py_dir}")
    else:
        url = (f"https://www.python.org/ftp/python/{version}/"
               f"python-{version}-embed-amd64.zip")
        zip_path = DIST_ROOT / f"_python-{version}-embed-amd64.zip"
        log(f"[2/7] 下载嵌入式 Python {version} ← {url}")
        try:
            urllib.request.urlretrieve(url, zip_path)
        except Exception as exc:  # noqa: BLE001
            raise SystemExit(
                f"下载失败：{url}\n{exc}\n"
                f"可手动下载该 zip 放到 {zip_path} 后重跑，或换 --python-version"
            )
        with zipfile.ZipFile(zip_path) as z:
            z.extractall(py_dir)
        zip_path.unlink(missing_ok=True)
        pth = next(py_dir.glob("python3*._pth"), None)
        if pth is None:
            raise SystemExit("嵌入式 Python 里没有 python3xx._pth，结构异常")

    # 隔离模式的 sys.path：解释器自带 zip + 当前目录 + 包根(..\..) + 依赖目录(..\site-packages)
    lines = [f"{pth.stem}.zip", ".", r"..\..", r"..\site-packages"]
    pth.write_text("\n".join(lines) + "\n", encoding="utf-8")
    log(f"      已写 {pth.name}：{lines}")


def install_deps(dst: Path) -> None:
    log("[3/7] 安装第三方依赖 → runtime\\site-packages（uv）")
    target = dst / "runtime" / "site-packages"
    target.mkdir(parents=True, exist_ok=True)
    py = dst / "runtime" / "python" / "python.exe"
    cmd = ["uv", "pip", "install", "--target", str(target),
           "--python", str(py), "-r", str(ROOT / "requirements.txt")]
    r = subprocess.run(cmd)
    if r.returncode != 0:
        raise SystemExit("依赖安装失败：请确认 uv 在 PATH，且 requirements.txt 可用")
    prune_site_packages(target)


# 各平台命令（sau_commands/*）都不会 import 这几个包，装进来纯属拖体积：
# - playwright：只有 tk_uploader / xhs_uploader 用，而这两个上传器没有任何 CLI 命令引用，
#   运行时（抖音/视频号/快手/小红书走 patchright，B站走 biliup）永远加载不到它；
# - xhs（含其唯一依赖 lxml 的入口）：同样只被未被引用的 xhs_uploader 使用。
# 保留 patchright、greenlet、pyee 等真正在用的浏览器依赖。
PRUNE_SITE_PACKAGES = ("playwright", "xhs")


def prune_site_packages(target: Path) -> None:
    """裁掉安装进来但运行时用不到的重包与字节码，显著缩小分发体积。"""
    removed = 0
    for name in PRUNE_SITE_PACKAGES:
        for d in (target / name, *target.glob(f"{name}-*.dist-info")):
            if d.is_dir():
                removed += _tree_size(d)
                shutil.rmtree(d, ignore_errors=True)
            elif d.exists():
                removed += d.stat().st_size
                d.unlink(missing_ok=True)
    # 清掉 *.pyc / __pycache__：运行时会重新生成，ZIP 里也不该带
    for pyc in target.rglob("*.pyc"):
        try:
            removed += pyc.stat().st_size
            pyc.unlink()
        except OSError:
            pass
    for cache in target.rglob("__pycache__"):
        shutil.rmtree(cache, ignore_errors=True)
    log(f"      已裁剪未用依赖与字节码：约 {removed / 1024 / 1024:.0f} MB")


def _tree_size(path: Path) -> int:
    total = 0
    for f in path.rglob("*"):
        try:
            if f.is_file():
                total += f.stat().st_size
        except OSError:
            pass
    return total


def copy_chromium(dst: Path, src: Path) -> None:
    log(f"[4/7] 复制 Chromium → browsers\\{src.name}")
    if not src.exists():
        raise SystemExit(
            f"找不到 Chromium：{src}\n"
            "先运行 `uv run patchright install chromium`，或用 --chromium 指定目录"
        )
    shutil.copytree(src, dst / "browsers" / src.name, dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns("__dirlock"))


def copy_biliup(dst: Path, src: Path) -> None:
    log(f"[5/7] 复制 B站 biliup → tools\\biliup")
    if not src.exists():
        raise SystemExit(f"找不到 biliup：{src}\n用 --biliup 指定 windows-x86_64 目录")
    shutil.copytree(src, dst / "tools" / "biliup", dirs_exist_ok=True)


_VBS = r'''Option Explicit
' 视频发布工作台 · 个人单机版启动器（免登录，仅本机 127.0.0.1）
' 用 python.exe（窗口样式 0 = 隐藏控制台）而非 pythonw：pythonw 无标准输出，
' 免密模式的启动横幅 print 会抛异常导致服务退出码 1。
Dim sh, fso, base, py, ok, i
Set sh = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
base = fso.GetParentFolderName(WScript.ScriptFullName)
py = base & "\runtime\python\python.exe"

Dim env
Set env = sh.Environment("PROCESS")
env("SAU_SOLO") = "1"
env("SAU_HOST") = "127.0.0.1"
env("SAU_PORT") = "8770"
env("PLAYWRIGHT_BROWSERS_PATH") = base & "\browsers"
env("SAU_BILIUP_BINARY") = base & "\tools\biliup\biliup.exe"
env("SAU_PYTHON") = py
env("PYTHONPATH") = base & "\runtime\site-packages"

sh.CurrentDirectory = base
sh.Run """" & py & """ -X utf8 -m internal_console.run 127.0.0.1 8770", 0, False

ok = False
For i = 1 To 60
    WScript.Sleep 500
    If Ready("http://127.0.0.1:8770/api/me") Then
        ok = True
        Exit For
    End If
Next
If ok Then
    sh.Run "http://127.0.0.1:8770", 1, False
Else
    MsgBox "工作台启动较慢或失败，请稍候在浏览器手动打开 http://127.0.0.1:8770", 48, "视频发布工作台"
End If

Function Ready(url)
    Dim http
    On Error Resume Next
    Set http = CreateObject("MSXML2.ServerXMLHTTP.6.0")
    If Err.Number <> 0 Then
        Ready = False
        Exit Function
    End If
    http.setTimeouts 1000, 1000, 1000, 1000
    http.Open "GET", url, False
    http.Send
    If Err.Number = 0 Then
        Ready = (http.Status >= 200 And http.Status < 500)
    Else
        Ready = False
    End If
    Err.Clear
    On Error GoTo 0
End Function
'''

_START_BAT = r'''@echo off
chcp 65001 >nul
set "base=%~dp0"
set "base=%base:~0,-1%"
set "SAU_SOLO=1"
set "SAU_HOST=127.0.0.1"
set "SAU_PORT=8770"
set "PLAYWRIGHT_BROWSERS_PATH=%base%\browsers"
set "SAU_BILIUP_BINARY=%base%\tools\biliup\biliup.exe"
set "SAU_PYTHON=%base%\runtime\python\python.exe"
set "PYTHONPATH=%base%\runtime\site-packages"
cd /d "%base%"
echo 前台启动工作台（调试用，关闭本窗口即停止）：http://127.0.0.1:8770
"%base%\runtime\python\python.exe" -m internal_console.run 127.0.0.1 8770
pause
'''

_STOP_BAT = r'''@echo off
chcp 65001 >nul
echo 正在停止工作台（端口 8770）...
set "found="
for /f "tokens=5" %%p in ('netstat -ano ^| findstr ":8770" ^| findstr "LISTENING"') do (
    taskkill /PID %%p /T /F >nul 2>&1
    set "found=1"
)
if defined found (echo 已停止。) else (echo 未发现正在运行的工作台。)
timeout /t 2 >nul
'''

_HEALTH_BAT = r'''@echo off
chcp 65001 >nul
set "base=%~dp0"
set "base=%base:~0,-1%"
set "SAU_PYTHON=%base%\runtime\python\python.exe"
set "PLAYWRIGHT_BROWSERS_PATH=%base%\browsers"
set "SAU_BILIUP_BINARY=%base%\tools\biliup\biliup.exe"
cd /d "%base%"
"%base%\runtime\python\python.exe" -X utf8 "internal_console\deploy\prepare.py" %*
echo.
pause
'''


def write_launchers(dst: Path) -> None:
    log("[6/7] 生成启动器 / 停止 / 体检脚本")
    # wscript 按系统 ANSI 读取 .vbs，中文必须用 UTF-16(BOM) 保存，否则弹窗乱码。
    vbs_bytes = b"\xff\xfe" + _VBS.replace("\r\n", "\n").replace("\n", "\r\n").encode("utf-16-le")
    (dst / "启动工作台.vbs").write_bytes(vbs_bytes)
    (dst / "start_console.bat").write_text(
        _START_BAT.replace("\r\n", "\n"), encoding="utf-8")
    (dst / "停止工作台.bat").write_text(
        _STOP_BAT.replace("\r\n", "\n"), encoding="utf-8")
    (dst / "新机器体检.bat").write_text(
        _HEALTH_BAT.replace("\r\n", "\n"), encoding="utf-8")


def _find_gcc() -> str | None:
    """找 MinGW gcc：PATH 优先，回退常见安装位置。"""
    exe = shutil.which("gcc")
    if exe:
        return exe
    for p in (r"C:\Program Files\mingw64\bin\gcc.exe",
              r"C:\mingw64\bin\gcc.exe"):
        if Path(p).exists():
            return p
    return None


def _compile_exe(gcc: str, src: Path, dst: Path, ascii_name: str,
                 final_name: str, libs: list[str]) -> bool:
    """编译一个静态 Win32 小程序。

    MinGW 8.1 处理中文输出路径时可能出错，所以先输出 ASCII 临时名，再改名为中文。
    """
    tmp = dst.parent / ascii_name
    target = dst / final_name
    cmd = [gcc, "-O2", "-municode", "-mwindows", "-static", "-s",
           "-finput-charset=UTF-8", "-o", str(tmp), str(src), *libs]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        detail = ((r.stderr or "") + (r.stdout or "")).strip()[-500:]
        log(f"      编译 {src.name} 失败：{detail}")
        tmp.unlink(missing_ok=True)
        return False
    target.unlink(missing_ok=True)
    shutil.move(str(tmp), str(target))
    log(f"      已生成 {final_name}（{target.stat().st_size / 1024:.0f} KB）")
    return True


def build_native_exes(dst: Path) -> None:
    """编译「启动工作台.exe / 停止工作台.exe」；缺 gcc 或失败只告警，不中断打包。"""
    gcc = _find_gcc()
    if not gcc:
        log("[6.5/7] 未找到 gcc，跳过原生 exe（仍可用「启动工作台.vbs」启动）")
        return
    log(f"[6.5/7] 编译原生启动器（{gcc}）")
    src = ROOT / "internal_console" / "deploy"
    ok1 = _compile_exe(gcc, src / "launcher.c", dst, "_launcher.exe",
                       "启动工作台.exe", ["-lwinhttp", "-lshell32", "-luser32"])
    ok2 = _compile_exe(gcc, src / "stopper.c", dst, "_stopper.exe",
                       "停止工作台.exe", ["-liphlpapi", "-lws2_32", "-luser32"])
    if not (ok1 and ok2):
        log("      原生 exe 未全部生成；「启动工作台.vbs」仍可兜底启动")


# 运行时产物/敏感数据一律不进包：data 首次启动自动重建，登录态跨机复制易触发风控。
SKIP_ZIP_DIRS = {("internal_console", "data"), ("internal_console", "tools"), ("cookies",)}


def _skip_in_zip(rel: Path) -> bool:
    parts = rel.parts
    for prefix in SKIP_ZIP_DIRS:
        if parts[:len(prefix)] == prefix:
            return True
    if "__pycache__" in parts or rel.suffix.lower() == ".pyc":
        return True
    # 发布过程中写在包根的一次性验证码文件
    if rel.name.startswith("verify_code_") and rel.suffix.lower() == ".txt":
        return True
    return False


def make_zip(dst: Path) -> Path:
    zpath = ROOT / f"{PKG_NAME}.zip"
    log(f"[7/7] 打包 → {zpath}")
    if zpath.exists():
        zpath.unlink()
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for f in dst.rglob("*"):
            if not f.is_file():
                continue
            rel = f.relative_to(dst)
            if _skip_in_zip(rel):
                continue
            z.write(f, Path(PKG_NAME) / rel)
    log(f"      完成：{zpath.stat().st_size / 1024 / 1024:.0f} MB")
    return zpath


def main() -> None:
    ap = argparse.ArgumentParser(description="构建 Windows 便携包（个人单机版）")
    ap.add_argument("--python-version", default=DEFAULT_EMBED,
                    help=f"嵌入式 Python 版本（默认 {DEFAULT_EMBED}，需 3.12.x）")
    ap.add_argument("--chromium", default=None,
                    help="Chromium 目录（默认 %%LOCALAPPDATA%%\\ms-playwright\\chromium-1208）")
    ap.add_argument("--biliup", default=None,
                    help="biliup windows-x86_64 目录（默认 ~/.social-auto-upload/...）")
    ap.add_argument("--keep", action="store_true",
                    help="复用已有 dist（不清理、已存在则跳过下载/解压）")
    ap.add_argument("--no-zip", action="store_true", help="只产出目录，不打包 ZIP")
    args = ap.parse_args()

    local = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    chromium = Path(args.chromium) if args.chromium else local / "ms-playwright" / "chromium-1208"
    biliup = (Path(args.biliup) if args.biliup
              else Path.home() / ".social-auto-upload" / "tools" / "biliup" / "windows-x86_64")

    if DIST_ROOT.exists():
        if args.keep:
            log(f"复用 dist：{DIST_ROOT}")
        else:
            shutil.rmtree(DIST_ROOT)
    pkg = DIST_ROOT / PKG_NAME
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "cookies").mkdir(exist_ok=True)

    copy_source(pkg)
    setup_python(pkg, args.python_version)
    install_deps(pkg)
    copy_chromium(pkg, chromium)
    copy_biliup(pkg, biliup)
    write_launchers(pkg)
    build_native_exes(pkg)
    if args.no_zip:
        log("[7/7] 跳过打包（--no-zip）")
    else:
        make_zip(pkg)
    log(f"\n完成！目录：{pkg}\n"
        f"分发：把「{PKG_NAME}.zip」或整个目录发给对方，解压后双击「启动工作台.exe」"
        f"（若被安全软件拦截，可改用「启动工作台.vbs」）。")


if __name__ == "__main__":
    if sys.version_info[:2] != (3, 12):
        log(f"[提示] 当前构建解释器为 {sys.version_info.major}.{sys.version_info.minor}，"
            "建议用 3.12 以保证原生 wheel 与运行时一致。")
    main()
