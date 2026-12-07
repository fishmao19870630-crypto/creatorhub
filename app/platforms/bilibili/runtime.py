"""biliup CLI 运行时：定位、可选下载、执行。

B站发布/登录依赖 biliup（https://github.com/biliup/biliup）可执行文件。
查找顺序：
1. 环境变量 ``BILIUP_BIN``（绝对路径，指向可执行文件）
2. ``~/.creatorhub/tools/biliup/<platform>-<arch>/biliup[.exe]``
3. PATH 中的 ``biliup``
找不到时可按需从 GitHub Releases 下载（可用 ``BILIUP_NO_DOWNLOAD=1`` 关闭）。
"""
from __future__ import annotations

import os
import platform as _platform
import shutil
import stat
import tarfile
import zipfile
from pathlib import Path

GITHUB_RELEASE_API = "https://api.github.com/repos/biliup/biliup/releases/latest"
LOCAL_ROOT = Path.home() / ".creatorhub" / "tools" / "biliup"

# 允许调优的超时（秒）
_DOWNLOAD_TIMEOUT = 180


def _system() -> str:
    value = (_platform.system() or "").strip().lower()
    if value == "darwin":
        return "macos"
    return value


def _machine() -> str:
    value = (_platform.machine() or "").strip().lower()
    return {"amd64": "x86_64", "x64": "x86_64", "arm64": "aarch64"}.get(value, value)


def _platform_key() -> str:
    return f"{_system()}-{_machine()}"


def build_biliup_path() -> Path:
    exe = "biliup.exe" if _system() == "windows" else "biliup"
    return LOCAL_ROOT / _platform_key() / exe


def _asset_patterns() -> tuple[str, ...]:
    return {
        "windows-x86_64": ("x86_64-windows.zip",),
        "linux-x86_64": ("x86_64-linux.tar.xz",),
        "linux-aarch64": ("aarch64-linux.tar.xz",),
        "linux-arm": ("arm-linux.tar.xz",),
        "macos-x86_64": ("x86_64-macos.tar.xz",),
        "macos-aarch64": ("aarch64-macos.tar.xz",),
    }.get(_platform_key(), ())


def find_biliup_binary() -> Path | None:
    """只查找，不下载。找不到返回 None。"""
    override = (os.environ.get("BILIUP_BIN") or "").strip()
    if override:
        path = Path(override)
        return path if path.is_file() else None
    local = build_biliup_path()
    if local.is_file():
        return local
    found = shutil.which("biliup") or shutil.which("biliup.exe")
    return Path(found) if found else None


def _pick_executable(root: Path) -> Path:
    candidates = [
        p for p in root.rglob("*")
        if p.is_file() and p.name.lower() in {"biliup", "biliup.exe", "biliupr", "biliupr.exe"}
    ]
    if not candidates:
        raise RuntimeError("biliup 压缩包内未找到可执行文件")
    candidates.sort(key=lambda p: len(str(p)))
    return candidates[0]


def _download_biliup(destination: Path) -> Path:
    """从 GitHub Releases 下载对应平台 biliup 并解压到 destination。"""
    import httpx  # 项目已有依赖

    patterns = _asset_patterns()
    if not patterns:
        raise RuntimeError(f"当前平台不受 biliup 支持：{_platform_key()}")

    with httpx.Client(timeout=_DOWNLOAD_TIMEOUT, follow_redirects=True,
                      headers={"User-Agent": "creatorhub-biliup"}) as client:
        release = client.get(GITHUB_RELEASE_API).json()
        asset = next(
            (a for a in release.get("assets", [])
             if any(p in a.get("name", "") for p in patterns)),
            None,
        )
        if not asset:
            raise RuntimeError(f"biliup 未找到匹配的发布包：{_platform_key()}")
        blob = client.get(asset["browser_download_url"]).content

    destination.parent.mkdir(parents=True, exist_ok=True)
    import tempfile

    with tempfile.TemporaryDirectory(prefix="biliup-dl-") as td:
        tmp = Path(td)
        archive = tmp / asset["name"]
        archive.write_bytes(blob)
        extract = tmp / "extract"
        extract.mkdir()
        if archive.suffix.lower() == ".zip":
            with zipfile.ZipFile(archive) as zf:
                zf.extractall(extract)
        else:
            with tarfile.open(archive, "r:xz") as tf:
                tf.extractall(extract)
        binary = _pick_executable(extract)
        shutil.copy2(binary, destination)
        if _system() != "windows":
            destination.chmod(destination.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return destination


def ensure_biliup_binary(allow_download: bool = True) -> Path:
    existing = find_biliup_binary()
    if existing:
        return existing
    if not allow_download or os.environ.get("BILIUP_NO_DOWNLOAD") == "1":
        raise RuntimeError(
            "未找到 biliup 可执行文件。请安装 biliup 并加入 PATH，"
            "或用环境变量 BILIUP_BIN 指向它；也可删除 BILIUP_NO_DOWNLOAD 允许自动下载。"
        )
    return _download_biliup(build_biliup_path())


def run_biliup_command(arguments: list[str], interactive: bool = False):
    """执行 biliup 子命令，返回 subprocess.CompletedProcess。"""
    import subprocess

    binary = ensure_biliup_binary(allow_download=True)
    command = [str(binary), *arguments]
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
