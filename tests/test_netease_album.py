"""网易云专辑解析与歌单分流的离线测试（不联网）。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from core.config import MusicPlayerConfig
from core.platform.netease import NetEaseMusic

PLUGIN_DIR = __import__("pathlib").Path(__file__).resolve().parents[1]


def _player() -> NetEaseMusic:
    item = {"__template_key": "netease", "enable": True, "priority": 2}
    cfg = SimpleNamespace(
        players=MusicPlayerConfig([item]), temp_dir=PLUGIN_DIR / ".test-tmp"
    )
    return NetEaseMusic(cfg)


@pytest.mark.asyncio
async def test_fetch_album_normalizes_songs_and_cover(monkeypatch) -> None:
    player = _player()

    async def fake_api(path, **kwargs):
        assert path == "/v1/album/321"
        return {
            "album": {
                "id": 321,
                "name": "测试专辑",
                "pic": 98765,
                "artist": {"name": "某歌手"},
                "description": "简介",
            },
            "songs": [
                {
                    "id": 1,
                    "name": "歌曲一",
                    "ar": [{"name": "某歌手"}],
                    "al": {"pic": 98765},
                    "dt": 200000,
                },
                {"id": 2, "name": "歌曲二", "ar": [], "al": {"pic": 98765}},
            ],
        }

    monkeypatch.setattr(player, "_api", fake_api)
    playlist = await player.fetch_album("https://music.163.com/album?id=321")
    assert playlist.id == "321"
    assert playlist.name == "测试专辑"
    assert playlist.creator == "某歌手"
    assert playlist.description == "简介"
    assert [song.id for song in playlist.songs] == ["1", "2"]
    assert playlist.songs[0].artists == "某歌手"
    assert playlist.cover_url and "98765.jpg" in playlist.cover_url


@pytest.mark.asyncio
async def test_fetch_playlist_routes_album_link(monkeypatch) -> None:
    player = _player()
    called = []

    async def fake_album(reference, limit=1000):
        called.append((reference, limit))
        return "album-result"

    monkeypatch.setattr(player, "fetch_album", fake_album)
    result = await player.fetch_playlist(
        "https://music.163.com/album?id=999", limit=20
    )
    assert result == "album-result"
    assert called == [("https://music.163.com/album?id=999", 20)]


@pytest.mark.asyncio
async def test_fetch_album_rejects_bad_reference(monkeypatch) -> None:
    player = _player()
    with pytest.raises(ValueError):
        await player.fetch_album("not-an-album")
