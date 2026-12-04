from __future__ import annotations

import os
import platform
import shutil
import stat
import subprocess
import tarfile
import tempfile
import time
import zipfile
from pathlib import Path

import requests


GITHUB_RELEASE_API = "https://api.github.com/repos/biliup/biliup/releases/latest"

# 国内网络访问 api.github.com / release 下载经常握手中断，按顺序回退。
# SAU_BILIUP_MIRROR 可指定自有加速前缀，例如 https://gh-proxy.com
MIRROR_ENV = "SAU_BILIUP_MIRROR"
DEFAULT_MIRRORS = ("https://gh-proxy.com", "https://ghfast.top", "https://ghproxy.net")

# 离线机器可直接指向一个已存在的 biliup 可执行文件，跳过所有下载逻辑。
BINARY_ENV = "SAU_BILIUP_BINARY"


def _mirror_prefixes() -> list[str]:
    """直连优先，其次环境变量指定的镜像，最后是内置候选。空串代表直连。"""
    prefixes = [""]
    custom = (os.environ.get(MIRROR_ENV) or "").strip().rstrip("/")
    if custom:
        prefixes.append(custom)
    for item in DEFAULT_MIRRORS:
        if item not in prefixes:
            prefixes.append(item)
    return prefixes


def _with_mirror(prefix: str, url: str) -> str:
    return f"{prefix}/{url}" if prefix else url


def _env_binary() -> Path | None:
    raw = (os.environ.get(BINARY_ENV) or "").strip()
    if not raw:
        return None
    path = Path(raw).expanduser()
    return path if path.exists() else None


def get_biliup_runtime_root() -> Path:
    return Path.home() / ".social-auto-upload" / "tools" / "biliup"


def _normalize_system(system_name: str | None = None) -> str:
    system_value = (system_name or platform.system()).strip().lower()
    if system_value == "darwin":
        return "macos"
    return system_value


def _normalize_machine(machine_name: str | None = None) -> str:
    machine_value = (machine_name or platform.machine()).strip().lower()
    aliases = {
        "amd64": "x86_64",
        "x64": "x86_64",
        "arm64": "aarch64",
    }
    return aliases.get(machine_value, machine_value)


def _build_platform_key(system_name: str | None = None, machine_name: str | None = None) -> str:
    return f"{_normalize_system(system_name)}-{_normalize_machine(machine_name)}"


def build_biliup_runtime_path(system_name: str | None = None) -> Path:
    executable_name = "biliup.exe" if _normalize_system(system_name) == "windows" else "biliup"
    return get_biliup_runtime_root() / _build_platform_key(system_name) / executable_name


def _build_biliup_version_path(system_name: str | None = None) -> Path:
    return build_biliup_runtime_path(system_name).with_name("version.txt")


def _select_release_asset(assets: list[dict]) -> dict:
    platform_key = _build_platform_key()
    preferred_patterns = {
        "windows-x86_64": ("x86_64-windows.zip",),
        "linux-x86_64": ("x86_64-linux.tar.xz",),
        "linux-aarch64": ("aarch64-linux.tar.xz",),
        "linux-arm": ("arm-linux.tar.xz",),
        "macos-x86_64": ("x86_64-macos.tar.xz",),
        "macos-aarch64": ("aarch64-macos.tar.xz",),
    }
    patterns = preferred_patterns.get(platform_key)
    if not patterns:
        raise RuntimeError(f"Unsupported biliup platform: {platform_key}")

    for asset in assets:
        asset_name = asset.get("name", "")
        if any(pattern in asset_name for pattern in patterns):
            return {
                "asset_name": asset_name,
                "asset_url": asset.get("browser_download_url", ""),
            }

    raise RuntimeError(f"No matching biliup release asset found for platform: {platform_key}")


def fetch_latest_release() -> dict:
    last_error: Exception | None = None
    for prefix in _mirror_prefixes():
        url = _with_mirror(prefix, GITHUB_RELEASE_API)
        for attempt in range(2):
            try:
                response = requests.get(
                    url,
                    headers={
                        "Accept": "application/vnd.github+json",
                        "User-Agent": "social-auto-upload",
                    },
                    timeout=30,
                )
                response.raise_for_status()
                payload = response.json()
                selected_asset = _select_release_asset(payload.get("assets", []))
                return {
                    "tag_name": payload.get("tag_name", ""),
                    "asset_name": selected_asset["asset_name"],
                    "asset_url": selected_asset["asset_url"],
                }
            except Exception as exc:  # 网络/解析失败都换下一个来源
                last_error = exc
                time.sleep(1)
    raise RuntimeError(
        f"无法获取 biliup 最新版本（已尝试直连与镜像）：{type(last_error).__name__}: {last_error}"
    ) from last_error


def read_local_biliup_version() -> str | None:
    version_path = _build_biliup_version_path()
    if not version_path.exists():
        return None
    return version_path.read_text(encoding="utf-8").strip() or None


def write_local_biliup_version(version: str) -> None:
    version_path = _build_biliup_version_path()
    version_path.parent.mkdir(parents=True, exist_ok=True)
    version_path.write_text(version, encoding="utf-8")


def _pick_executable(extract_root: Path) -> Path:
    candidates = []
    for path in extract_root.rglob("*"):
        if not path.is_file():
            continue
        lower_name = path.name.lower()
        if lower_name in {"biliup", "biliup.exe", "biliupr", "biliupr.exe"}:
            candidates.append(path)
    if not candidates:
        raise RuntimeError("Downloaded biliup archive does not contain a runnable executable")
    candidates.sort(key=lambda item: len(str(item)))
    return candidates[0]


def _download_archive(asset_url: str, archive_path: Path, asset_name: str) -> None:
    """带镜像回退的流式下载，失败会换下一个来源重试。"""
    last_error: Exception | None = None
    for prefix in _mirror_prefixes():
        url = _with_mirror(prefix, asset_url)
        for attempt in range(2):
            try:
                with requests.get(url, stream=True, timeout=(20, 120)) as response:
                    response.raise_for_status()
                    written = 0
                    with archive_path.open("wb") as file_obj:
                        for chunk in response.iter_content(chunk_size=1024 * 512):
                            if chunk:
                                file_obj.write(chunk)
                                written += len(chunk)
                # 防止被镜像的错误页/截断文件蒙混过关
                if written < 1024 * 1024:
                    raise RuntimeError(f"下载内容过小（{written} 字节），可能被拦截或截断")
                return
            except Exception as exc:
                last_error = exc
                archive_path.unlink(missing_ok=True)
                time.sleep(1)
    raise RuntimeError(
        f"下载 {asset_name} 失败（已尝试直连与镜像）：{type(last_error).__name__}: {last_error}"
    ) from last_error


def download_biliup_asset(release: dict, destination: Path) -> Path:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="biliup-download-") as temp_dir:
        temp_root = Path(temp_dir)
        archive_path = temp_root / release["asset_name"]
        _download_archive(release["asset_url"], archive_path, release["asset_name"])

        extract_root = temp_root / "extract"
        extract_root.mkdir(parents=True, exist_ok=True)
        if archive_path.suffix.lower() == ".zip":
            with zipfile.ZipFile(archive_path) as zip_file:
                zip_file.extractall(extract_root)
        else:
            with tarfile.open(archive_path, "r:xz") as tar_file:
                tar_file.extractall(extract_root)

        extracted_binary = _pick_executable(extract_root)
        temp_binary = destination.with_suffix(f"{destination.suffix}.tmp")
        shutil.copy2(extracted_binary, temp_binary)
        temp_binary.replace(destination)
        if _normalize_system() != "windows":
            destination.chmod(destination.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return destination


def ensure_biliup_binary(force_check: bool = True) -> Path:
    custom = _env_binary()
    if custom is not None:
        return custom

    binary_path = build_biliup_runtime_path()
    local_version = read_local_biliup_version()

    # 默认优先复用本地已存在的 biliup，避免每次执行都去请求 GitHub latest release。
    if binary_path.exists() and not force_check:
        return binary_path

    try:
        release = fetch_latest_release()
    except Exception:
        # 如果本地已经有可执行的 biliup，就在 GitHub 限流/网络失败时直接复用本地版本。
        if binary_path.exists():
            return binary_path
        raise

    latest_version = release["tag_name"]
    if binary_path.exists() and local_version == latest_version:
        return binary_path

    download_biliup_asset(release, binary_path)
    write_local_biliup_version(latest_version)
    return binary_path


def run_biliup_command(arguments: list[str], interactive: bool = False) -> subprocess.CompletedProcess[str]:
    binary_path = ensure_biliup_binary(force_check=False)
    command = [str(binary_path), *arguments]
    if interactive:
        return subprocess.run(command, check=False)
    return subprocess.run(
        command,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
