"""音频处理工具。

QQ 语音条（PTT）对文件格式非常敏感：把 m4a/flac 改个后缀当 mp3 发出去，
客户端或 OneBot 的转码器往往只能解出前面一段，于是出现"语音条不完整"。
这里的工具负责：

* 通过文件头嗅探真实容器格式（不看后缀）；
* 用 ffprobe / ffmpeg 读取真实时长，用于校验下载是否完整；
* 需要时用 ffmpeg 真正转码成标准 MP3 / AMR，而不是改后缀。
"""

from __future__ import annotations

import asyncio
import os
import shutil
from pathlib import Path

from astrbot.api import logger

__all__ = [
    "find_ffmpeg",
    "list_encoders",
    "prepare_voice",
    "probe_duration",
    "register_binary_dir",
    "sniff_audio_format",
    "sniff_audio_header",
    "supports_encoder",
]

# 常见音频容器的扩展名，用于下载后按真实格式命名
_FORMAT_SUFFIX = {
    "mp3": ".mp3",
    "flac": ".flac",
    "m4a": ".m4a",
    "aac": ".aac",
    "ogg": ".ogg",
    "opus": ".opus",
    "wav": ".wav",
    "amr": ".amr",
    "silk": ".silk",
    "aiff": ".aiff",
}

_FFMPEG_CACHE: dict[str, str | None] = {}
_ENCODER_CACHE: dict[str, frozenset[str]] = {}
_DURATION_CACHE: dict[str, float | None] = {}
_MANAGED_DIRS: list[Path] = []

# AMR-NB 编码器名；只有 ffmpeg 带 libopencore-amr 时才会出现
AMR_ENCODER = "libopencore_amrnb"
MP3_ENCODER = "libmp3lame"


def sniff_audio_header(head: bytes) -> str | None:
    """根据一段文件头字节判断音频真实格式。

    与 :func:`sniff_audio_format` 共用同一套判定规则，供「下载前只拉前 2 KB
    校验音频头」使用，因此不依赖文件落盘。

    Args:
        head: 文件开头的字节，建议至少 12 字节。

    Returns:
        识别出的格式标识（mp3/flac/m4a/...），无法识别时返回 None。
    """
    if len(head) < 4:
        return None
    if head[:4] == b"fLaC":
        return "flac"
    if head[:5] == b"#!AMR":
        return "amr"
    if head[:5] == b"#!SILK":
        return "silk"
    if head[:6] == b"#!SILK_":
        return "silk"
    if head[:4] == b"OggS":
        return "opus" if b"OpusHead" in head[:64] else "ogg"
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "wav"
    if head[:4] == b"FORM" and head[8:12] in (b"AIFF", b"AIFC"):
        return "aiff"
    if head[:3] == b"ID3":
        return "mp3"
    if head[4:8] == b"ftyp":
        return "m4a"
    if head[0] == 0xFF and (head[1] & 0xE0) == 0xE0:
        # ADTS AAC 的 layer 位为 0，其余视为 MPEG 音频帧
        return "aac" if (head[1] >> 1) & 0x03 == 0 else "mp3"
    return None


def sniff_audio_format(path: str | Path) -> str | None:
    """根据文件头判断音频真实格式。

    Args:
        path: 待检测的音频文件。

    Returns:
        识别出的格式标识（mp3/flac/m4a/...），无法识别时返回 None。
    """
    try:
        with open(path, "rb") as file:
            head = file.read(64)
    except OSError:
        return None
    return sniff_audio_header(head)


def suffix_for_format(fmt: str | None) -> str:
    """返回格式对应的扩展名，未知时回落到 .mp3。"""
    return _FORMAT_SUFFIX.get(fmt or "", ".mp3")


def register_binary_dir(directory: str | Path) -> None:
    """登记插件自带的二进制目录（一键安装的 ffmpeg 会放在这里）。

    Args:
        directory: 存放 ffmpeg/ffprobe 的目录。
    """
    path = Path(directory).expanduser()
    if path in _MANAGED_DIRS:
        return
    _MANAGED_DIRS.append(path)
    # 目录新增后需要重新解析，否则之前的"未找到"结果会被缓存
    _FFMPEG_CACHE.clear()


def find_ffmpeg(override: str | None = None) -> str | None:
    """定位 ffmpeg 可执行文件。

    查找顺序：配置指定路径 → 插件托管目录 → 系统 PATH。

    Args:
        override: 配置中手动指定的 ffmpeg 路径或所在目录。

    Returns:
        可执行的 ffmpeg 路径，未找到时返回 None。
    """
    key = (override or "").strip()
    if key in _FFMPEG_CACHE:
        return _FFMPEG_CACHE[key]

    exe_name = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
    resolved: str | None = None
    if key:
        candidate = Path(key).expanduser()
        if candidate.is_dir():
            exe = candidate / exe_name
            resolved = str(exe) if exe.is_file() else None
        elif candidate.is_file():
            resolved = str(candidate)
        if resolved is None:
            logger.warning(f"配置的 ffmpeg 路径无效：{key}")

    if resolved is None:
        for directory in _MANAGED_DIRS:
            exe = directory / exe_name
            if exe.is_file():
                resolved = str(exe)
                break

    if resolved is None:
        resolved = shutil.which("ffmpeg")
    _FFMPEG_CACHE[key] = resolved
    return resolved


async def list_encoders(ffmpeg: str | None = None) -> frozenset[str]:
    """列出 ffmpeg 支持的编码器名称。

    Args:
        ffmpeg: 可选的 ffmpeg 路径覆盖。

    Returns:
        编码器名称集合，无法执行时返回空集合。
    """
    binary = find_ffmpeg(ffmpeg)
    if not binary:
        return frozenset()
    if binary in _ENCODER_CACHE:
        return _ENCODER_CACHE[binary]

    code, output = await _run([binary, "-hide_banner", "-encoders"])
    names: set[str] = set()
    if code == 0:
        for line in output.splitlines():
            parts = line.split()
            # 形如 " A....D libmp3lame  libmp3lame ..."：首列是能力标记，次列是编码器名
            if len(parts) >= 2 and parts[0].startswith("A") and parts[1].isidentifier():
                names.add(parts[1])
    _ENCODER_CACHE[binary] = frozenset(names)
    return _ENCODER_CACHE[binary]


async def supports_encoder(name: str, ffmpeg: str | None = None) -> bool:
    """判断 ffmpeg 是否提供某个音频编码器。"""
    return name in await list_encoders(ffmpeg)



def _find_ffprobe(ffmpeg: str) -> str | None:
    """在 ffmpeg 同目录下寻找 ffprobe。"""
    probe = Path(ffmpeg).with_name("ffprobe.exe" if os.name == "nt" else "ffprobe")
    if probe.is_file():
        return str(probe)
    return shutil.which("ffprobe")


async def _run(command: list[str]) -> tuple[int, str]:
    """执行外部命令并收集输出。

    合并 stdout 与 stderr：``-encoders``、``-version`` 打在 stdout，
    ``-i`` 的媒体信息打在 stderr，两边都需要。
    """
    try:
        process = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except (OSError, NotImplementedError) as exc:
        return -1, str(exc)
    stdout, stderr = await process.communicate()
    text = stdout.decode("utf-8", errors="ignore") + stderr.decode(
        "utf-8", errors="ignore"
    )
    return process.returncode or 0, text


def _parse_ffmpeg_duration(text: str) -> float | None:
    """从 ffmpeg 输出里解析 ``Duration: 00:03:45.67``。"""
    marker = text.find("Duration:")
    if marker < 0:
        return None
    raw = text[marker + len("Duration:") :].split(",")[0].strip()
    parts = raw.split(":")
    if len(parts) != 3:
        return None
    try:
        hours, minutes, seconds = (float(part) for part in parts)
    except ValueError:
        return None
    return hours * 3600 + minutes * 60 + seconds


async def probe_duration(path: str | Path, ffmpeg: str | None = None) -> float | None:
    """读取音频真实时长（秒）。

    优先使用 ffprobe，缺失时退化为解析 ffmpeg 的输出；两者都不可用时返回 None。

    Args:
        path: 音频文件路径。
        ffmpeg: 可选的 ffmpeg 路径覆盖。

    Returns:
        时长（秒），无法识别时返回 None。
    """
    target = Path(path)
    try:
        stat = target.stat()
    except OSError:
        return None
    cache_key = f"{target}:{stat.st_size}"
    if cache_key in _DURATION_CACHE:
        return _DURATION_CACHE[cache_key]

    binary = find_ffmpeg(ffmpeg)
    duration: float | None = None
    if binary:
        probe = _find_ffprobe(binary)
        if probe:
            code, output = await _run(
                [
                    probe,
                    "-v",
                    "error",
                    "-show_entries",
                    "format=duration",
                    "-of",
                    "default=noprint_wrappers=1:nokey=1",
                    str(target),
                ]
            )
            if code == 0:
                text = output.strip().splitlines()
                if text:
                    try:
                        duration = float(text[0])
                    except ValueError:
                        duration = None
        if duration is None:
            _, output = await _run([binary, "-hide_banner", "-i", str(target)])
            duration = _parse_ffmpeg_duration(output)

    if len(_DURATION_CACHE) >= 512:
        _DURATION_CACHE.pop(next(iter(_DURATION_CACHE)))
    _DURATION_CACHE[cache_key] = duration
    return duration


def _transcode_args(
    target_format: str, bitrate: str, max_seconds: int, encoders: frozenset[str]
) -> list[str]:
    """构造 ffmpeg 编码参数。

    Args:
        target_format: 目标格式（mp3 / amr / opus）。
        bitrate: MP3 码率。
        max_seconds: 大于 0 时截断到该时长。
        encoders: 当前 ffmpeg 支持的编码器集合，用于显式指定可用的编码器。
    """
    args = ["-vn", "-map_metadata", "-1"]
    if target_format == "amr":
        args += ["-ac", "1", "-ar", "8000", "-b:a", "12.2k", "-f", "amr"]
        if AMR_ENCODER in encoders:
            args += ["-c:a", AMR_ENCODER]
    elif target_format == "opus":
        args += ["-ac", "2", "-ar", "48000", "-b:a", "64k"]
        if "libopus" in encoders:
            args += ["-c:a", "libopus"]
        args += ["-f", "opus"]
    else:
        args += ["-ac", "2", "-ar", "44100", "-b:a", bitrate]
        if MP3_ENCODER in encoders:
            args += ["-c:a", MP3_ENCODER]
        args += ["-f", "mp3"]
    if max_seconds > 0:
        args += ["-t", str(max_seconds)]
    return args



async def prepare_voice(
    path: str | Path,
    *,
    ffmpeg: str | None = None,
    target_format: str = "mp3",
    bitrate: str = "128k",
    max_seconds: int = 0,
    force: bool = False,
) -> Path:
    """把音频转换为适合语音条发送的文件。

    已经是目标格式（且未要求强制转码）时直接返回原文件，避免无谓的转码开销。

    Args:
        path: 原始音频文件。
        ffmpeg: 可选的 ffmpeg 路径。
        target_format: 目标格式，支持 mp3 / amr / opus。
        bitrate: MP3 码率。
        max_seconds: 大于 0 时截断到指定时长。
        force: 即使格式已匹配也重新编码。

    Returns:
        转换后的文件路径；无法转换时返回原文件。
    """
    source = Path(path)
    if not source.is_file():
        return source

    target_format = (target_format or "mp3").strip().lower()
    if target_format not in ("mp3", "amr", "opus"):
        target_format = "mp3"

    detected = sniff_audio_format(source)
    if (
        not force
        and detected == target_format
        and (target_format != "mp3" or source.suffix.lower() == ".mp3")
        and max_seconds <= 0
    ):
        return source

    binary = find_ffmpeg(ffmpeg)
    if not binary:
        if detected and detected != target_format:
            logger.warning(
                f"未找到 ffmpeg，无法把 {detected} 转为 {target_format}，"
                "语音条可能不完整；可在群里发送「安装音频工具」自动安装，"
                "或在配置中填写 ffmpeg_path"
            )
        return source

    encoders = await list_encoders(binary)
    if target_format == "amr" and AMR_ENCODER not in encoders:
        # 大多数发行版 ffmpeg 出于专利原因不带 AMR 编码器，直接转 MP3 更省一次失败
        logger.info(
            f"当前 ffmpeg 不含 {AMR_ENCODER}，AMR 语音条不可用，改用 MP3"
        )
        return await prepare_voice(
            source,
            ffmpeg=ffmpeg,
            target_format="mp3",
            bitrate=bitrate,
            max_seconds=max_seconds,
            force=True,
        )

    output = source.with_name(
        f"{source.stem}_voice{'_t' + str(max_seconds) if max_seconds > 0 else ''}"
        f".{target_format}"
    )
    try:
        cached = output.stat()
        if (
            not force
            and cached.st_size > 0
            and cached.st_mtime >= source.stat().st_mtime
        ):
            # 源文件未变化时直接复用上次的转码结果（下载缓存固定文件名后，
            # 同一首歌重复点播可跳过 ffmpeg 重编码）。
            logger.debug(f"语音转码缓存命中：{output.name}")
            return output
    except OSError:
        pass
    if output.exists():
        output.unlink(missing_ok=True)

    command = [
        binary,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(source),
        *_transcode_args(target_format, bitrate, max_seconds, encoders),
        str(output),
    ]
    code, output_text = await _run(command)

    if code != 0 or not output.is_file() or output.stat().st_size == 0:
        # AMR 编码器并非所有 ffmpeg 构建都包含，失败时回落到 MP3
        if target_format == "amr":
            logger.warning(f"AMR 转码失败，回落到 MP3：{output_text.strip()[:200]}")
            return await prepare_voice(
                source,
                ffmpeg=ffmpeg,
                target_format="mp3",
                bitrate=bitrate,
                max_seconds=max_seconds,
                force=True,
            )
        logger.warning(f"音频转码失败，使用原始文件：{output_text.strip()[:200]}")
        output.unlink(missing_ok=True)
        return source

    logger.debug(
        f"音频转码完成：{detected or '未知'} -> {target_format}，"
        f"{source.stat().st_size / 1024:.1f} KB -> {output.stat().st_size / 1024:.1f} KB"
    )
    return output
