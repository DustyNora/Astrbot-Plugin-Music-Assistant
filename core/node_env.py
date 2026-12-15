"""Node.js 运行环境的检测与一键安装。

栖弦等 LX 内置音源通过 ``core.lx_runtime`` 在受限 Node 子进程里执行 JS 脚本，
需要本机有 Node.js 20+（支持 ``--permission`` 权限模式）。本模块让控制台的
环境卡片能检测 Node 是否可用，并在缺失时一键下载官方二进制到插件托管目录
``<data_dir>/bin``，装完无需重启——运行时每次解析都会重新定位可执行文件。

ffmpeg 的检测/安装复用同样的托管目录机制（:mod:`core.audio_tools`）。
"""

from __future__ import annotations

import asyncio
import os
import platform
import shutil
import stat
import tarfile
import tempfile
import zipfile
from pathlib import Path

import aiohttp

from astrbot.api import logger

from .audio_tools import register_binary_dir

__all__ = ["check_node", "find_node", "install_node", "NODE_VERSION"]

# 固定到一个支持 --permission 的 LTS 版本，避免每次浮动。
NODE_VERSION = "22.11.0"

# 官方源 + 国内镜像，按顺序尝试（内网/海外至少一个能通）。
_DOWNLOAD_TEMPLATES = (
    "https://nodejs.org/dist/v{version}/{filename}",
    "https://registry.npmmirror.com/-/binary/node/v{version}/{filename}",
    "https://mirrors.tuna.tsinghua.edu.cn/nodejs-release/v{version}/{filename}",
)


def _exe_name() -> str:
    return "node.exe" if os.name == "nt" else "node"


def _archive_name() -> str:
    """返回官方发行包文件名（含版本与平台架构）。"""
    system = platform.system()
    machine = platform.machine().lower()
    arch = "arm64" if machine in {"arm64", "aarch64"} else "x64"
    if system == "Windows":
        return f"node-v{NODE_VERSION}-win-{arch}.zip"
    if system == "Darwin":
        return f"node-v{NODE_VERSION}-darwin-{arch}.tar.gz"
    return f"node-v{NODE_VERSION}-linux-{arch}.tar.xz"


def find_node() -> str | None:
    """定位 Node 可执行文件：插件托管目录优先，其次系统 PATH。"""
    from . import audio_tools

    exe = _exe_name()
    for bin_dir in audio_tools._MANAGED_DIRS:
        candidate = Path(bin_dir) / exe
        if candidate.is_file():
            return str(candidate)
    return shutil.which("node") or shutil.which("nodejs")


async def _node_version(path: str) -> str:
    try:
        proc = await asyncio.create_subprocess_exec(
            path,
            "--version",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        output, _ = await asyncio.wait_for(proc.communicate(), timeout=8)
        return output.decode("utf-8", "ignore").strip().lstrip("v") or ""
    except Exception:
        return ""


def _version_at_least_20(version: str) -> bool:
    try:
        return int(version.split(".")[0]) >= 20
    except (ValueError, IndexError):
        return False


async def check_node() -> dict:
    """检测 Node 是否可用及是否支持 LX 运行时所需的权限模式。

    Returns:
        ``{"ok": bool, "path": str, "version": str, "permission": bool}``
    """
    path = find_node()
    if not path:
        return {"ok": False, "path": "", "version": "", "permission": False}
    version = await _node_version(path)
    permission = _version_at_least_20(version)
    return {
        "ok": bool(version),
        "path": path,
        "version": version,
        "permission": permission,
    }


def _extract_node(archive: Path, bin_dir: Path) -> Path | None:
    """从官方压缩包里取出 node 可执行文件，写入托管 bin 目录。"""
    exe = _exe_name()
    wanted = {exe}
    target = bin_dir / exe
    written = 0

    def is_target(member: str) -> bool:
        return Path(member).name in wanted

    if zipfile.is_zipfile(archive):
        with zipfile.ZipFile(archive) as bundle:
            for info in bundle.infolist():
                if info.is_dir() or not is_target(info.filename):
                    continue
                with bundle.open(info) as source, open(target, "wb") as out:
                    shutil.copyfileobj(source, out)
                written += 1
    else:
        with tarfile.open(archive, mode="r:*") as bundle:
            for member in bundle:
                if not member.isfile() or not is_target(member.name):
                    continue
                source = bundle.extractfile(member)
                if source is None:
                    continue
                with source, open(target, "wb") as out:
                    shutil.copyfileobj(source, out)
                written += 1

    if not written or not target.is_file():
        return None
    if os.name != "nt":
        target.chmod(target.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return target


async def install_node(data_dir: str | Path, *, force: bool = False) -> dict:
    """下载官方 Node 二进制到 ``<data_dir>/bin`` 并登记为托管目录。

    已存在可用版本时默认跳过；``force=True`` 强制重装。多镜像依次尝试，
    下载后校验版本号非空、主版本 >= 20。

    Returns:
        ``{"ok": bool, "version": str, "message": str}``
    """
    from .ffmpeg_installer import managed_bin_dir

    bin_dir = managed_bin_dir(data_dir)
    bin_dir.mkdir(parents=True, exist_ok=True)
    target = bin_dir / _exe_name()

    if not force and target.is_file():
        current = await _node_version(str(target))
        if _version_at_least_20(current):
            register_binary_dir(bin_dir)
            return {
                "ok": True,
                "version": current,
                "message": f"Node.js 已就绪（v{current}）",
            }

    filename = _archive_name()
    errors: list[str] = []
    with tempfile.TemporaryDirectory() as temporary:
        archive = Path(temporary) / filename
        downloaded = False
        for template in _DOWNLOAD_TEMPLATES:
            url = template.format(version=NODE_VERSION, filename=filename)
            label = urlsplit_host(url)
            try:
                timeout = aiohttp.ClientTimeout(total=240, sock_read=60)
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    async with session.get(url, allow_redirects=True) as response:
                        if response.status != 200:
                            errors.append(f"{label}：HTTP {response.status}")
                            continue
                        with open(archive, "wb") as out:
                            async for chunk in response.content.iter_chunked(1 << 20):
                                out.write(chunk)
                if archive.is_file() and archive.stat().st_size > 1024 * 1024:
                    downloaded = True
                    break
                errors.append(f"{label}：文件过小")
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 逐个镜像尝试
                errors.append(f"{label}：{type(exc).__name__}: {exc}")

        if not downloaded:
            message = "Node.js 下载失败：" + "；".join(errors[-3:])
            logger.warning(message)
            return {"ok": False, "version": "", "message": message}

        try:
            extracted = _extract_node(archive, bin_dir)
        except Exception as exc:  # noqa: BLE001
            extracted = None
            errors.append(f"解压失败：{type(exc).__name__}: {exc}")
        if extracted is None:
            message = "Node.js 解压失败：" + "；".join(errors[-3:])
            logger.warning(message)
            return {"ok": False, "version": "", "message": message}

    version = await _node_version(str(target))
    if not _version_at_least_20(version):
        message = f"Node.js 版本不满足要求：{version or '无法读取'}"
        logger.warning(message)
        return {"ok": False, "version": version, "message": message}

    register_binary_dir(bin_dir)
    logger.info(f"Node.js 已安装到托管目录：{target}（v{version}）")
    return {
        "ok": True,
        "version": version,
        "message": f"Node.js 已安装（v{version}），LX 音源可直接使用",
    }


def urlsplit_host(url: str) -> str:
    """提取下载地址主机名用于日志，避免把整条长 URL 打进提示。"""
    from urllib.parse import urlsplit

    return urlsplit(url).netloc or "下载源"
