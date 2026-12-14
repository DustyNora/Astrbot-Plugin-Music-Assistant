"""audio_tools 的离线单元测试。

只依赖文件头与 ffmpeg（缺失时自动跳过），不访问网络。
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from core import audio_tools
from core.audio_tools import (
    find_ffmpeg,
    prepare_voice,
    probe_duration,
    sniff_audio_format,
    suffix_for_format,
)


def _make_audio(tmp_path: Path, name: str, *, seconds: int, codec: str) -> Path:
    """用 ffmpeg 生成一段测试音频。"""
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        pytest.skip("ffmpeg 不可用")
    target = tmp_path / name
    args = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency=440:duration={seconds}",
    ]
    if codec == "aac":
        args += ["-c:a", "aac", "-f", "mp4"]
    else:
        args += ["-c:a", "libmp3lame"]
    args.append(str(target))
    subprocess.run(args, check=True)
    return target


def test_sniff_by_magic_bytes(tmp_path: Path):
    """格式识别应基于文件头，而不是扩展名。"""
    flac = tmp_path / "a.mp3"
    flac.write_bytes(b"fLaC" + b"\x00" * 64)
    assert sniff_audio_format(flac) == "flac"

    m4a = tmp_path / "b.mp3"
    m4a.write_bytes(b"\x00\x00\x00\x20ftypM4A " + b"\x00" * 64)
    assert sniff_audio_format(m4a) == "m4a"

    mp3 = tmp_path / "c.bin"
    mp3.write_bytes(b"ID3" + b"\x00" * 64)
    assert sniff_audio_format(mp3) == "mp3"

    amr = tmp_path / "d.bin"
    amr.write_bytes(b"#!AMR\n" + b"\x00" * 64)
    assert sniff_audio_format(amr) == "amr"


def test_suffix_fallback():
    assert suffix_for_format("flac") == ".flac"
    assert suffix_for_format(None) == ".mp3"
    assert suffix_for_format("unknown-format") == ".mp3"


@pytest.mark.asyncio
async def test_without_ffmpeg_returns_source(tmp_path: Path, monkeypatch):
    """没有 ffmpeg 时应原样返回，而不是丢弃文件。"""
    source = tmp_path / "x.mp3"
    source.write_bytes(b"fLaC" + b"\x00" * 64)
    monkeypatch.setattr(audio_tools, "find_ffmpeg", lambda override=None: None)
    assert await prepare_voice(source, target_format="mp3") == source


@pytest.mark.asyncio
async def test_transcode_m4a_to_mp3(tmp_path: Path):
    """m4a 改成 .mp3 后缀的常见情况必须真转码。"""
    source = _make_audio(tmp_path, "fake.mp3", seconds=6, codec="aac")
    assert sniff_audio_format(source) == "m4a"

    output = await prepare_voice(source, target_format="mp3")
    assert output != source
    assert sniff_audio_format(output) == "mp3"

    duration = await probe_duration(output)
    assert duration is not None and 5.0 <= duration <= 7.0


@pytest.mark.asyncio
async def test_mp3_passthrough(tmp_path: Path):
    source = _make_audio(tmp_path, "plain.mp3", seconds=5, codec="mp3")
    assert await prepare_voice(source, target_format="mp3") == source


@pytest.mark.asyncio
async def test_max_seconds_trims(tmp_path: Path):
    source = _make_audio(tmp_path, "long.mp3", seconds=10, codec="mp3")
    output = await prepare_voice(source, target_format="mp3", max_seconds=3)
    duration = await probe_duration(output)
    assert duration is not None and duration <= 4.0
