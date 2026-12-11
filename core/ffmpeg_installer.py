"""ffmpeg 一键安装。

语音条转码依赖 ffmpeg，但发行包必须控制在 16 MiB 以内，塞不进几十兆的静态
构建，因此改为按需下载：

* 优先使用配置里指定的 ffmpeg；
* 其次使用插件数据目录下的 ``bin/ffmpeg``（本模块安装到这里）；
* 再次查系统 PATH；
* 都没有时，发一次 ``安装音频工具`` 即可自动下载并校验。

下载后会实际执行 ``-encoders`` 检查是否带 ``libopencore_amrnb``（AMR 语音条）
与 ``libmp3lame``（MP3 语音条），结果如实回报给用户。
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
from dataclasses import dataclass, field
from pathlib import Path

import aiohttp

from astrbot.api import logger

from .audio_tools import AMR_ENCODER, MP3_ENCODER, find_ffmpeg, list_encoders, register_binary_dir

__all__ = [
    "InstallResult",
    "ensure_ffmpeg",
    "install_ffmpeg",
    "managed_bin_dir",
]

_BINARIES = ("ffmpeg", "ffprobe")

# GitHub 直连偶尔不通，按顺序尝试镜像前缀
_MIRROR_PREFIXES = ("", "https://ghfast.top/", "https://ghproxy.net/")


def _machine_is_x86() -> bool:
    machine = platform.machine().lower()
    return machine in {"x86_64", "amd64", "x64", "i386", "i686"}


def _platform_key() -> str:
    if os.name == "nt":
        return "windows"
    return "darwin" if platform.system() == "Darwin" else "linux"


def _sources() -> list[tuple[str, list[str]]]:
    """按当前系统与架构返回候选下载源。"""
    key = _platform_key()
    arm = "arm64" if not _machine_is_x86() else "x86"
    table: dict[str, list[tuple[str, list[str]]]] = {
        "windows": [
            (
                "BtbN GPL 构建",
                [
                    "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/"
                    "ffmpeg-master-latest-win64-gpl.zip"
                ],
            ),
            (
                "gyan.dev 构建",
                ["https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"],
            ),
        ],
        "linux": [
            (
                "BtbN GPL 构建",
                [
                    "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/"
                    f"ffmpeg-master-latest-linux{'' if arm == 'x86' else 'arm64'}-gpl.tar.xz"
                ],
            ),
            (
                "johnvansickle 静态构建",
                [
                    "https://johnvansickle.com/ffmpeg/releases/"
                    f"ffmpeg-release-{'amd64' if arm == 'x86' else 'arm64'}-static.tar.xz"
                ],
            ),
        ],
        "darwin": [
            (
                "evermeet 构建",
                [
                    "https://evermeet.cx/ffmpeg/getrelease/zip",
                    "https://evermeet.cx/ffprobe/getrelease/zip",
                ],
            ),
        ],
    }
    return table.get(key, [])



@dataclass(slots=True)
class InstallResult:
    """安装结果。"""

    ok: bool
    ffmpeg: str = ""
    message: str = ""
    source: str = ""
    encoders: frozenset[str] = field(default_factory=frozenset)

    @property
    def has_amr(self) -> bool:
        return AMR_ENCODER in self.encoders

    @property
    def has_mp3(self) -> bool:
        return MP3_ENCODER in self.encoders

    def describe(self) -> str:
        """生成适合直接发到群里的说明。"""
        if not self.ok:
            return self.message
        parts = []
        parts.append("AMR 编码器可用" if self.has_amr else "AMR 编码器不可用，语音条自动改用 MP3")
        if not self.has_mp3:
            parts.append("MP3 编码器缺失，建议改用其它构建")
        detail = "，".join(parts)
        return f"ffmpeg 已就绪（{self.source}）：{detail}"


def managed_bin_dir(data_dir: str | Path) -> Path:
    """返回插件托管二进制的目录（``<data_dir>/bin``）。"""
    return Path(data_dir) / "bin"


def _exe_name(name: str) -> str:
    return f"{name}.exe" if os.name == "nt" else name


def _installed_ffmpeg(data_dir: str | Path) -> Path | None:
    exe = managed_bin_dir(data_dir) / _exe_name("ffmpeg")
    return exe if exe.is_file() else None


def _extract_binaries(archive: Path, bin_dir: Path) -> int:
    """从 zip / tar.xz 压缩包里取出 ffmpeg 与 ffprobe。

    Returns:
        实际写出的文件数量。
    """
    # 不同构建里可能带 .exe 也可能不带，两种都接受
    wanted = {name for item in _BINARIES for name in (item, f"{item}.exe")}
    written = 0

    def target_for(member: str) -> Path | None:
        name = Path(member).name
        if name.lower() not in wanted:
            return None
        return bin_dir / name

    if zipfile.is_zipfile(archive):
        with zipfile.ZipFile(archive) as bundle:
            for info in bundle.infolist():
                destination = target_for(info.filename)
                if destination is None or info.is_dir():
                    continue
                with bundle.open(info) as source, open(destination, "wb") as out:
                    shutil.copyfileobj(source, out)
                written += 1
    else:
        with tarfile.open(archive, mode="r:*") as bundle:
            for member in bundle:
                destination = target_for(member.name)
                if destination is None or not member.isfile():
                    continue
                source = bundle.extractfile(member)
                if source is None:
                    continue
                with source, open(destination, "wb") as out:
                    shutil.copyfileobj(source, out)
                written += 1

    if os.name != "nt":
        for name in wanted:
            path = bin_dir / name
            if path.is_file():
                path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return written


async def _download(url: str, target: Path, proxy: str | None) -> None:
    """流式下载到目标文件，避免大文件占满内存。"""
    timeout = aiohttp.ClientTimeout(total=1800, sock_read=120)
    headers = {"User-Agent": "Mozilla/5.0 (compatible; astrbot-plugin-music)"}
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(url, headers=headers, proxy=proxy or None) as resp:
            if resp.status != 200:
                raise RuntimeError(f"HTTP {resp.status}")
            total = int(resp.headers.get("Content-Length") or 0)
            done = 0
            next_mark = 4 * 1024 * 1024
            with open(target, "wb") as file:
                async for chunk in resp.content.iter_chunked(256 * 1024):
                    file.write(chunk)
                    done += len(chunk)
                    if done >= next_mark:
                        logger.info(
                            f"正在下载 ffmpeg：{done / 1024 / 1024:.0f} MiB"
                            + (f" / {total / 1024 / 1024:.0f} MiB" if total else "")
                        )
                        next_mark += 4 * 1024 * 1024


async def _candidates(url: str) -> list[str]:
    """为 GitHub 链接生成镜像候选地址。"""
    if "github.com" not in url and "githubusercontent" not in url:
        return [url]
    return [f"{prefix}{url}" for prefix in _MIRROR_PREFIXES]


async def install_ffmpeg(
    data_dir: str | Path,
    *,
    proxy: str | None = None,
    force: bool = False,
) -> InstallResult:
    """下载并安装带 AMR 编码器的 ffmpeg。

    Args:
        data_dir: 插件数据目录，二进制会放到 ``<data_dir>/bin``。
        proxy: 可选代理地址。
        force: 已存在时是否重新下载。

    Returns:
        安装结果，包含实际可用的编码器。
    """
    bin_dir = managed_bin_dir(data_dir)
    bin_dir.mkdir(parents=True, exist_ok=True)
    register_binary_dir(bin_dir)

    existing = _installed_ffmpeg(data_dir)
    if existing and not force:
        encoders = await list_encoders(str(existing))
        return InstallResult(
            ok=True,
            ffmpeg=str(existing),
            source="已安装",
            encoders=encoders,
        )

    sources = _sources()
    if not sources:
        return InstallResult(
            ok=False,
            message=f"暂不支持自动安装：{platform.system()} {platform.machine()}，请手动安装 ffmpeg 后填写 ffmpeg_path",
        )

    errors: list[str] = []
    for label, urls in sources:
        with tempfile.TemporaryDirectory(prefix="ffmpeg-dl-") as tmp:
            archive = Path(tmp) / "download"
            downloaded = False
            for url in urls:
                for candidate in await _candidates(url):
                    try:
                        logger.info(f"尝试从 {candidate} 下载 ffmpeg（{label}）")
                        await _download(candidate, archive, proxy)
                        downloaded = True
                        break
                    except Exception as exc:
                        errors.append(f"{candidate.split('?')[0]}: {type(exc).__name__} {exc}")
                        logger.debug(f"下载失败 {candidate}: {exc}")
                if not downloaded:
                    break
            if not downloaded:
                continue

            try:
                count = _extract_binaries(archive, bin_dir)
            except Exception as exc:
                errors.append(f"{label} 解压失败：{exc}")
                continue
            if count == 0:
                errors.append(f"{label} 压缩包中没有找到 ffmpeg")
                continue

            binary = bin_dir / _exe_name("ffmpeg")
            encoders = await list_encoders(str(binary))
            if not encoders:
                errors.append(f"{label} 安装后无法执行 ffmpeg")
                binary.unlink(missing_ok=True)
                continue

            logger.info(f"ffmpeg 安装完成：{binary}（{label}）")
            return InstallResult(
                ok=True,
                ffmpeg=str(binary),
                source=label,
                encoders=encoders,
            )

    detail = "；".join(errors[-3:]) if errors else "未知原因"
    message = (
        "ffmpeg 自动安装失败，可稍后重试「安装音频工具」，"
        f"或手动安装后在配置里填写 ffmpeg_path。失败详情：{detail}"
    )
    logger.warning(message)
    return InstallResult(ok=False, message=message)


async def ensure_ffmpeg(
    data_dir: str | Path,
    *,
    ffmpeg_path: str = "",
    proxy: str | None = None,
    auto: bool = True,
) -> InstallResult:
    """确保有可用的 ffmpeg：已有就复用，没有且允许时自动安装。

    Args:
        data_dir: 插件数据目录。
        ffmpeg_path: 配置中手动指定的路径。
        proxy: 可选代理地址。
        auto: 找不到时是否自动下载。

    Returns:
        安装结果；未找到且不允许自动安装时 ``ok`` 为 False。
    """
    found = find_ffmpeg(ffmpeg_path)
    if found:
        encoders = await list_encoders(found)
        return InstallResult(ok=True, ffmpeg=found, source="现有安装", encoders=encoders)
    if not auto:
        return InstallResult(
            ok=False,
            message="未找到 ffmpeg；可在群里发送「安装音频工具」自动安装，或在配置里填写 ffmpeg_path",
        )
    return await install_ffmpeg(data_dir, proxy=proxy)


async def _selftest() -> None:  # pragma: no cover - 手动调试用
    root = Path(tempfile.mkdtemp(prefix="ffmpeg-selftest-"))
    result = await install_ffmpeg(root)
    print(result.describe())
    await asyncio.sleep(0)


if __name__ == "__main__":  # pragma: no cover
    asyncio.run(_selftest())
