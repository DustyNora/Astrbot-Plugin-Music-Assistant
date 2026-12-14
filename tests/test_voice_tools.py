"""语音条格式自适应与 ffmpeg 安装相关的最小单元测试。"""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

from types import SimpleNamespace

import pytest

from core import audio_tools
from core.ffmpeg_installer import (
    _extract_binaries,
    ensure_ffmpeg,
    install_ffmpeg,
    managed_bin_dir,
)
from core.voice_format import VoiceFormatMemory
from core.sender import (
    QQ_OFFICIAL_PLATFORMS,
    VOICE_DURATION_LIMIT_SEC,
    _voice_bitrate_for_size,
    _voice_duration_over_limit,
)



def test_voice_duration_over_limit() -> None:
    """仅 QQ 官方 5 分钟上限；未知时长不拦，截断配置按截断后算。"""
    limit_ms = VOICE_DURATION_LIMIT_SEC * 1000
    assert _voice_duration_over_limit(limit_ms - 1000) is False   # 4:59
    assert _voice_duration_over_limit(limit_ms) is False          # 整 5 分钟
    assert _voice_duration_over_limit(limit_ms + 1000) is True    # 5:01
    assert _voice_duration_over_limit(None) is False
    assert _voice_duration_over_limit(0) is False
    # 用户配了截断到 180s：6 分钟的歌截断后可发，不该被预检拦掉
    assert _voice_duration_over_limit(360000, 180) is False
    # 截断值大于上限时仍按上限判断
    assert _voice_duration_over_limit(360000, 400) is True


def test_duration_limit_only_for_qq_official() -> None:
    """5 分钟上限只适用于 QQ 官方富媒体接口。"""
    assert "qq_official" in QQ_OFFICIAL_PLATFORMS
    assert "qq_official_webhook" in QQ_OFFICIAL_PLATFORMS
    assert "qq_official_v2" in QQ_OFFICIAL_PLATFORMS
    assert "aiocqhttp" not in QQ_OFFICIAL_PLATFORMS
    assert "weixin" not in QQ_OFFICIAL_PLATFORMS
    assert "wecom" not in QQ_OFFICIAL_PLATFORMS


def test_voice_bitrate_by_source_size() -> None:
    """大文件按体积降码率，规避平台语音条软限制；小文件保 128k 音质。"""
    assert _voice_bitrate_for_size(1 * 1024 * 1024) == "128k"
    assert _voice_bitrate_for_size(8 * 1024 * 1024) == "128k"
    assert _voice_bitrate_for_size(9 * 1024 * 1024) == "96k"
    assert _voice_bitrate_for_size(16 * 1024 * 1024) == "96k"
    assert _voice_bitrate_for_size(17 * 1024 * 1024) == "64k"


def _always(value: bool):
    """生成一个固定返回值的异步桩。"""

    async def _check(*args, **kwargs) -> bool:
        return value

    return _check


def test_memory_prefers_last_success(tmp_path: Path) -> None:
    memory = VoiceFormatMemory(tmp_path / "voice.json", ("mp3", "amr"))
    assert memory.order("aiocqhttp") == ["mp3", "amr"]

    memory.mark_ok("aiocqhttp", "amr")
    assert memory.order("aiocqhttp") == ["amr", "mp3"]

    # 重新加载后依然记得
    reloaded = VoiceFormatMemory(tmp_path / "voice.json", ("mp3", "amr"))
    assert reloaded.order("aiocqhttp") == ["amr", "mp3"]


def test_memory_pushes_failed_format_last(tmp_path: Path) -> None:
    memory = VoiceFormatMemory(tmp_path / "voice.json", ("mp3", "amr"))
    memory.mark_bad("wecom", "mp3")
    assert memory.order("wecom") == ["amr", "mp3"]

    # 换成可用后不再标记为失败
    memory.mark_ok("wecom", "mp3")
    assert memory.order("wecom") == ["mp3", "amr"]


def test_memory_survives_broken_file(tmp_path: Path) -> None:
    path = tmp_path / "voice.json"
    path.write_text("{not json", encoding="utf-8")
    memory = VoiceFormatMemory(path, ("mp3", "amr"))
    assert memory.order("x") == ["mp3", "amr"]
    memory.mark_ok("x", "amr")
    assert json.loads(path.read_text(encoding="utf-8"))["x"]["ok"] == "amr"


@pytest.mark.asyncio
async def test_prepare_voice_falls_back_without_amr(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "song.mp3"
    source.write_bytes(b"ID3" + b"\x00" * 64)

    monkeypatch.setattr(audio_tools, "find_ffmpeg", lambda override=None: "/fake/ffmpeg")

    async def fake_encoders(binary=None):
        return frozenset({"libmp3lame"})

    monkeypatch.setattr(audio_tools, "list_encoders", fake_encoders)
    result = await audio_tools.prepare_voice(source, target_format="amr")
    # 没有 AMR 编码器时直接回落 MP3，而源文件本身就是 MP3，无需转码
    assert result == source


@pytest.mark.asyncio
async def test_ensure_ffmpeg_without_auto(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        "core.ffmpeg_installer.find_ffmpeg", lambda override=None: None
    )
    result = await ensure_ffmpeg(tmp_path, auto=False)
    assert result.ok is False
    assert "安装音频工具" in result.message


def test_extract_binaries_from_zip(tmp_path: Path) -> None:
    bundle = tmp_path / "ffmpeg.zip"
    with zipfile.ZipFile(bundle, "w") as archive:
        archive.writestr("ffmpeg-build/bin/ffmpeg", b"fake")
        archive.writestr("ffmpeg-build/bin/ffprobe", b"fake")
        archive.writestr("ffmpeg-build/README.txt", b"ignore me")

    bin_dir = managed_bin_dir(tmp_path / "data")
    bin_dir.mkdir(parents=True)
    assert _extract_binaries(bundle, bin_dir) == 2
    assert (bin_dir / "ffmpeg").is_file()
    assert not (bin_dir / "README.txt").exists()


@pytest.mark.asyncio
async def test_install_failure_is_reported(tmp_path: Path, monkeypatch) -> None:
    async def boom(url: str, target: Path, proxy: str | None) -> None:
        raise RuntimeError("no network")

    monkeypatch.setattr("core.ffmpeg_installer._download", boom)
    result = await install_ffmpeg(tmp_path)
    assert result.ok is False
    assert "安装音频工具" in result.message


def _fake_sender(tmp_path: Path, voice_format: str, memory=None):
    """构造一个只填了语音相关字段的 sender，避免拉起完整依赖。"""
    from core.sender import VOICE_FORMAT_CHOICES, MusicSender

    sender = object.__new__(MusicSender)
    sender.cfg = SimpleNamespace(
        send_config=SimpleNamespace(voice_format=voice_format, ffmpeg_path="")
    )
    sender.voice_memory = memory or VoiceFormatMemory(
        tmp_path / "voice.json", VOICE_FORMAT_CHOICES
    )
    return sender


@pytest.mark.asyncio
async def test_auto_format_order_uses_memory(tmp_path: Path, monkeypatch) -> None:
    from core.sender import VOICE_FORMAT_CHOICES

    monkeypatch.setattr("core.sender.supports_encoder", _always(True))
    memory = VoiceFormatMemory(tmp_path / "voice.json", VOICE_FORMAT_CHOICES)
    sender = _fake_sender(tmp_path, "auto", memory)
    event = SimpleNamespace(get_platform_name=lambda: "aiocqhttp")

    assert await sender._voice_formats(event) == ["mp3", "amr"]

    memory.mark_ok("aiocqhttp", "amr")
    assert await sender._voice_formats(event) == ["amr", "mp3"]

    memory.mark_bad("aiocqhttp", "amr")
    assert await sender._voice_formats(event) == ["mp3", "amr"]


@pytest.mark.asyncio
async def test_auto_format_skips_amr_without_encoder(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("core.sender.supports_encoder", _always(False))
    sender = _fake_sender(tmp_path, "auto")
    event = SimpleNamespace(get_platform_name=lambda: "aiocqhttp")
    assert await sender._voice_formats(event) == ["mp3"]


@pytest.mark.asyncio
async def test_manual_format_is_respected(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("core.sender.supports_encoder", _always(True))
    sender = _fake_sender(tmp_path, "amr")
    event = SimpleNamespace(get_platform_name=lambda: "aiocqhttp")
    assert await sender._voice_formats(event) == ["amr"]


@pytest.mark.asyncio
async def test_voice_drop_error_skips_retry_and_hints_pilk(
    tmp_path: Path, monkeypatch
) -> None:
    """适配器丢弃语音（空 markdown 特征错误）时不再重试格式与直发链接。"""
    import core.sender as sender_mod
    from core.sender import _voice_dropped_by_adapter

    assert _voice_dropped_by_adapter("Record 组件：无效 markdown content")
    assert not _voice_dropped_by_adapter("HTTP 请求返回 520")

    monkeypatch.setattr("core.sender.supports_encoder", _always(True))
    sender = _fake_sender(tmp_path, "auto")

    deliver_calls: list[str] = []
    notified: list[str] = []

    async def fake_deliver(event, path):
        deliver_calls.append(path.suffix)
        return False, "Record 组件：无效 markdown content"

    async def fake_prepare(path, fmt):
        return path

    async def fake_duration(path, song):
        return None

    async def fake_notify(event, duration, detail=""):
        notified.append(detail)

    sender._deliver_record = fake_deliver
    sender._prepare_voice = fake_prepare
    sender._log_voice_duration = fake_duration
    sender._notify_voice_failed = fake_notify

    class _Rec:
        @staticmethod
        def fromURL(url: str):
            raise AssertionError("语音被适配器丢弃时不应再尝试直发链接")

    monkeypatch.setattr(sender_mod, "Record", _Rec)

    event = SimpleNamespace(get_platform_name=lambda: "qq_official")
    ok = await sender._send_record_local(event, tmp_path / "a.mp3")

    assert ok is False
    assert deliver_calls == [".mp3"]  # 没有重试 amr
    assert notified and "pilk" in notified[0]


@pytest.mark.asyncio
async def test_voice_duration_reject_skips_retry_and_url(
    tmp_path: Path, monkeypatch
) -> None:
    """服务端拒绝超长语音（时长超过限制）时止损：不重试格式、不直发链接。"""
    import core.sender as sender_mod
    from core.sender import _voice_duration_rejected

    assert _voice_duration_rejected("直发链接：上传音频时长超过限制")
    assert not _voice_duration_rejected("HTTP 请求返回 520")

    monkeypatch.setattr("core.sender.supports_encoder", _always(True))
    sender = _fake_sender(tmp_path, "auto")

    deliver_calls: list[str] = []
    notified: list[str] = []

    async def fake_deliver(event, path):
        deliver_calls.append(path.suffix)
        return False, "Record 组件：上传音频时长超过限制"

    async def fake_prepare(path, fmt):
        return path

    async def fake_duration(path, song):
        return 321.0

    async def fake_notify(event, duration, detail=""):
        notified.append(detail)

    sender._deliver_record = fake_deliver
    sender._prepare_voice = fake_prepare
    sender._log_voice_duration = fake_duration
    sender._notify_voice_failed = fake_notify

    class _Rec:
        @staticmethod
        def fromURL(url: str):
            raise AssertionError("时长超限后不应再尝试直发链接")

    monkeypatch.setattr(sender_mod, "Record", _Rec)

    event = SimpleNamespace(get_platform_name=lambda: "qq_official")
    ok = await sender._send_record_local(event, tmp_path / "a.mp3")

    assert ok is False
    assert deliver_calls == [".mp3"]  # 没有重试 amr
    assert sender._voice_limit_hit is True  # 供 send_song 跳过其余语音方式
    assert notified and "限制" in notified[0]
