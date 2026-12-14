"""下载缓存与转码缓存的离线测试。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from core.audio_tools import prepare_voice, sniff_audio_format
from core.model import Platform, Song
from core.platform.base import BaseMusicPlayer


class _StubPlayer(BaseMusicPlayer):
    platform = Platform(name="stub", display_name="Stub")

    async def fetch_songs(self, keyword, **kwargs):  # pragma: no cover
        return []

    async def fetch_extra(self, song, **kwargs):  # pragma: no cover
        return song

    async def fetch_lyrics(self, song, **kwargs):  # pragma: no cover
        return ""

    async def fetch_comments(self, song, **kwargs):  # pragma: no cover
        return []


def _make_player(tmp_path: Path) -> _StubPlayer:
    player = _StubPlayer.__new__(_StubPlayer)
    player.cfg = SimpleNamespace(temp_dir=tmp_path)
    player.session = None
    return player


def _make_song(song_id: str, url: str) -> Song:
    return Song(id=song_id, audio_url=url, name="测试歌")


def _fake_download_bytes() -> bytes:
    # 以 ID3 开头，sniff 出 mp3 后缀
    return b"ID3" + b"\x00" * 128


@pytest.mark.asyncio
async def test_download_audio_reuses_cache(tmp_path: Path, monkeypatch):
    """同一首歌第二次下载应直接命中缓存，不再发起 HTTP。"""
    player = _make_player(tmp_path)
    song = _make_song("10086", "https://cdn.example.com/a.mp3")

    async def fake_download_to(url, file_path):
        file_path.write_bytes(_fake_download_bytes())
        return True, ""

    monkeypatch.setattr(player, "_download_to", fake_download_to)
    first = await player.download_audio(song)
    assert first is not None and first.is_file()
    assert first.parent.name == "audio_cache"
    assert sniff_audio_format(first) == "mp3"

    async def must_not_download(url, file_path):  # pragma: no cover
        raise AssertionError("缓存命中后不应再次下载")

    monkeypatch.setattr(player, "_download_to", must_not_download)
    second = await player.download_audio(song)
    assert second == first


@pytest.mark.asyncio
async def test_download_cache_separates_urls_and_songs(tmp_path: Path, monkeypatch):
    """不同歌曲或不同链接应落在不同缓存条目。"""
    player = _make_player(tmp_path)

    async def fake_download_to(url, file_path):
        file_path.write_bytes(_fake_download_bytes())
        return True, ""

    monkeypatch.setattr(player, "_download_to", fake_download_to)
    a = await player.download_audio(_make_song("1", "https://cdn.example.com/a.mp3"))
    b = await player.download_audio(_make_song("2", "https://cdn.example.com/a.mp3"))
    c = await player.download_audio(_make_song("1", "https://cdn.example.com/b.mp3"))
    assert len({a, b, c}) == 3


@pytest.mark.asyncio
async def test_download_cache_prunes_oldest(tmp_path: Path, monkeypatch):
    """缓存超过数量上限时应按最旧优先清理。"""
    player = _make_player(tmp_path)
    monkeypatch.setattr(_StubPlayer, "AUDIO_CACHE_MAX_FILES", 2)

    async def fake_download_to(url, file_path):
        file_path.write_bytes(_fake_download_bytes())
        return True, ""

    monkeypatch.setattr(player, "_download_to", fake_download_to)
    paths = [
        await player.download_audio(_make_song(str(i), f"https://cdn.example.com/{i}.mp3"))
        for i in range(3)
    ]
    remaining = list((tmp_path / "audio_cache").glob("audio_*"))
    assert len(remaining) == 2
    assert paths[0] not in remaining  # 最旧的第一个应被清理
    assert paths[2] in remaining


@pytest.fixture
def enabled_audio_probe(monkeypatch):
    """预检专项用例必须显式覆盖公共离线开关。"""
    monkeypatch.setattr(BaseMusicPlayer, "AUDIO_PROBE_ENABLED", True)


class _FakeBody:
    def __init__(self, data: bytes):
        self.data = data
        self.read_sizes: list[int] = []

    async def read(self, size: int) -> bytes:
        self.read_sizes.append(size)
        return self.data[:size]


class _FakeResponse:
    def __init__(self, status: int, headers: dict[str, str], body: bytes = b""):
        self.status = status
        self.headers = headers
        self.content = _FakeBody(body)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None


class _FakeSession:
    def __init__(self, response: _FakeResponse | Exception):
        self.response = response
        self.calls: list[tuple[str, dict]] = []

    def get(self, url: str, **kwargs):
        self.calls.append((url, kwargs))
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


@pytest.mark.asyncio
async def test_probe_audio_url_rejects_forbidden_status(enabled_audio_probe):
    player = _make_player(Path("."))
    player.platform_cfg = SimpleNamespace(proxy="")
    session = _FakeSession(_FakeResponse(403, {}))
    player._get_session = lambda: session

    ok, reason = await player.probe_audio_url("https://cdn.example.com/song.mp3")

    assert (ok, reason) == (False, "HTTP 403")
    assert session.calls[0][1]["headers"]["Range"] == "bytes=0-2047"


@pytest.mark.asyncio
async def test_probe_audio_url_rejects_html_and_accepts_audio_header(enabled_audio_probe):
    player = _make_player(Path("."))
    player.platform_cfg = SimpleNamespace(proxy="")

    html_session = _FakeSession(
        _FakeResponse(200, {"Content-Type": "text/html"}, b"<html>forbidden</html>")
    )
    player._get_session = lambda: html_session
    assert await player.probe_audio_url("https://cdn.example.com/error") == (
        False,
        "返回 text/html 而非音频",
    )

    audio_session = _FakeSession(
        _FakeResponse(206, {"Content-Type": "audio/flac"}, b"fLaC" + bytes(2044))
    )
    player._get_session = lambda: audio_session
    assert await player.probe_audio_url("https://cdn.example.com/song.flac") == (True, "")
    assert audio_session.calls[0][1]["headers"]["Range"] == "bytes=0-2047"
    assert audio_session.response.content.read_sizes == [2048]


@pytest.mark.asyncio
async def test_probe_audio_url_rejects_unknown_full_length_body(enabled_audio_probe):
    player = _make_player(Path("."))
    player.platform_cfg = SimpleNamespace(proxy="")
    body = bytes((index % 251) + 1 for index in range(2048))
    player._get_session = lambda: _FakeSession(
        _FakeResponse(206, {"Content-Type": "application/octet-stream"}, body)
    )

    assert await player.probe_audio_url("https://cdn.example.com/unknown") == (
        False,
        "音频头无法识别",
    )


@pytest.mark.asyncio
async def test_probe_audio_url_network_error_does_not_abort_download_fallback(enabled_audio_probe):
    player = _make_player(Path("."))
    player.platform_cfg = SimpleNamespace(proxy="")
    player._get_session = lambda: _FakeSession(OSError("network down"))

    assert await player.probe_audio_url("https://cdn.example.com/song.mp3") == (True, "")


@pytest.mark.asyncio
async def test_prepare_voice_reuses_transcode_output(tmp_path: Path, monkeypatch):
    """源文件未变时二次转码应直接复用输出，不重跑 ffmpeg。"""
    ffmpeg = __import__("core.audio_tools", fromlist=["find_ffmpeg"]).find_ffmpeg()
    if not ffmpeg:
        pytest.skip("ffmpeg 不可用")
    source = tmp_path / "song.m4a"
    source.write_bytes(b"\x00\x00\x00\x20ftypM4A " + b"\x00" * 64)
    assert sniff_audio_format(source) == "m4a"

    # 输出文件已存在（模拟上次转码结果）
    expected = tmp_path / "song_voice.mp3"
    expected.write_bytes(b"ID3" + b"\x00" * 32)

    from core import audio_tools as at

    # 先预热编码器缓存：list_encoders 内部也走 _run，不能被下面的桩拦截
    await at.list_encoders(ffmpeg)

    async def must_not_run(command):  # pragma: no cover
        raise AssertionError("缓存命中后不应再次转码")

    monkeypatch.setattr(at, "_run", must_not_run)
    output = await prepare_voice(source, target_format="mp3")
    assert output == expected
