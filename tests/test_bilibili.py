"""哔哩哔哩音源的离线单元测试（桩掉网络，不访问真实接口）。"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.model import Song
from core.platform.bilibili import (
    BilibiliMusic,
    _format_lrc_time,
    _mixin_key,
    _parse_duration_ms,
    _to_query,
)


def _cfg(tmp_path: Path, **overrides) -> SimpleNamespace:
    values = {
        "enable": True, "priority": 6, "quality": "exhigh", "cookies": "", "proxy": "",
        "trigger_words": [], "default_sub_source": None, "base_url": "",
        "subscription_url": "", "builtin_source": None, "api_token": "", "region": None,
        "uin": "", "enc_sec_key": "", "enc_params": "",
        "search_order": "totalrank", "music_only": True, "compat_mp4": False,
    }
    values.update(overrides)
    item = SimpleNamespace(**values)
    return SimpleNamespace(
        players=SimpleNamespace(bilibili=item),
        platforms=[], temp_dir=tmp_path, data_dir=tmp_path,
    )


def test_to_query_sorted_and_escaped() -> None:
    assert _to_query({"b": "1 2", "a": 3, "empty": ""}) == "a=3&b=1%202"


def test_mixin_key_uses_wbi_table() -> None:
    key = _mixin_key("abc", "def")
    assert key and len(key) <= 32
    assert key == _mixin_key("abc", "def")
    assert key != _mixin_key("def", "abc")


def test_parse_duration_ms() -> None:
    assert _parse_duration_ms(210) == 210000
    assert _parse_duration_ms(210000) == 210000
    assert _parse_duration_ms("03:54") == 234000
    assert _parse_duration_ms("bad") is None


def test_format_lrc_time() -> None:
    assert _format_lrc_time(0) == "00:00.00"
    assert _format_lrc_time(65.23) == "01:05.23"


def test_to_song_maps_fields_and_params() -> None:
    song = BilibiliMusic._to_song({
        "bvid": "BV1xx411c7mD", "aid": 12345, "cid": 6789,
        "title": "测试 <b>歌曲</b> &amp; 音乐", "duration": 234,
        "pic": "//img.example.com/cover.jpg",
        "owner": {"name": "UP主"},
    })
    assert song is not None
    assert song.source == "bilibili"
    assert song.name == "测试 歌曲 & 音乐"
    assert song.artists == "UP主"
    assert song.duration == 234000
    assert song.cover_url == "https://img.example.com/cover.jpg"
    assert song.source_params == {"bvid": "BV1xx411c7mD", "aid": "12345", "cid": "6789"}


def test_choose_stream_by_quality() -> None:
    dash = {
        "audio": [
            {"id": 30216, "baseUrl": "u64"},
            {"id": 30232, "baseUrl": "u132"},
            {"id": 30280, "baseUrl": "u192"},
        ],
        "flac": {"audio": {"id": 30251, "baseUrl": "uflac"}},
    }
    assert BilibiliMusic._choose_stream(dash, "hires")["id"] == 30251
    assert BilibiliMusic._choose_stream(dash, "exhigh")["id"] == 30280
    assert BilibiliMusic._choose_stream(dash, "standard")["id"] == 30232
    # DASH 无音轨时返回 None
    assert BilibiliMusic._choose_stream({}, "exhigh") is None


@pytest.mark.asyncio
async def test_fetch_songs_stubs_api(tmp_path: Path, monkeypatch) -> None:
    player = BilibiliMusic(_cfg(tmp_path))

    async def fake_api(path, params=None, **kwargs):
        assert "search" in path
        assert params["tids"] == 3
        return {"result": [
            {"bvid": "BV1", "aid": 1, "title": "歌1", "duration": 200, "owner": {"name": "A"}},
            {"bvid": "BV1", "aid": 1, "title": "重复", "duration": 200, "owner": {"name": "A"}},
            {"bvid": "BV2", "aid": 2, "title": "歌2", "duration": 180, "owner": {"name": "B"}},
        ]}

    monkeypatch.setattr(player, "_api", fake_api)
    songs = await player.fetch_songs("晴天", 10)
    assert [s.id for s in songs] == ["BV1", "BV2"]


@pytest.mark.asyncio
async def test_fetch_extra_resolves_dash_and_fills_cid(tmp_path: Path, monkeypatch) -> None:
    player = BilibiliMusic(_cfg(tmp_path))
    song = Song(id="BV1", source="bilibili", source_params={"bvid": "BV1", "aid": 1})

    calls: list[str] = []

    async def fake_api(path, params=None, **kwargs):
        calls.append(path)
        if "view" in path:
            return {"cid": 999, "aid": 1}
        if "playurl" in path:
            return {"dash": {"audio": [
                {"id": 30216, "baseUrl": "u64"},
                {"id": 30280, "baseUrl": "u192"},
            ]}}
        return {}

    monkeypatch.setattr(player, "_api", fake_api)
    result = await player.fetch_extra(song)
    assert result.audio_url == "u192"
    assert result.quality == "192K"
    assert result.source_params["cid"] == "999"
    assert any("view" in c for c in calls)


@pytest.mark.asyncio
async def test_fetch_lyrics_subtitle_to_lrc(tmp_path: Path, monkeypatch) -> None:
    player = BilibiliMusic(_cfg(tmp_path))
    song = Song(
        id="BV1", source="bilibili",
        source_params={"bvid": "BV1", "aid": 1, "cid": 9},
    )

    async def fake_api(path, params=None, **kwargs):
        if "v2" in path:
            return {"subtitle": {"subtitles": [{"lan": "zh-CN", "subtitle_url": "https://sub.example/x.json"}]}}
        return {}

    async def fake_raw(url, **kwargs):
        return {"body": [
            {"from": 0, "content": "第一句"},
            {"from": 1.5, "content": "♪ 第二句 ♫"},
        ]}

    monkeypatch.setattr(player, "_api", fake_api)
    monkeypatch.setattr(player, "_raw_json", fake_raw)
    result = await player.fetch_lyrics(song)
    assert result.lyrics == "[00:00.00]第一句\n[00:01.50]第二句"


@pytest.mark.asyncio
async def test_fetch_comments_handles_string_content_and_top_replies(tmp_path: Path, monkeypatch) -> None:
    """置顶评论在 top_replies 且 content 可能是纯字符串。"""
    player = BilibiliMusic(_cfg(tmp_path))
    song = Song(id="BV1", source="bilibili", source_params={"bvid": "BV1", "aid": 1})

    async def fake_api(path, params=None, **kwargs):
        return {
            "replies": [],
            "top_replies": [
                {"content": "置顶文本", "member": {"uname": "UP"}, "like": 5, "ctime": 1700000000},
                {"content": {"message": "普通评论"}, "member": {"uname": "A"}, "like": 1, "ctime": 1700000001},
            ],
        }

    monkeypatch.setattr(player, "_api", fake_api)
    result = await player.fetch_comments(song)
    assert len(result.comments) == 2
    assert result.comments[0]["content"] == "置顶文本"
    assert result.comments[1]["content"] == "普通评论"


def test_platform_registered() -> None:
    names = {p.platform.name for p in BilibiliMusic.get_all_subclass()}
    assert "bilibili" in names


def test_bilibili_schema_exposes_search_and_compat_options() -> None:
    schema = json.loads(
        (Path(__file__).resolve().parents[1] / "_conf_schema.json").read_text(encoding="utf-8")
    )
    items = schema["platforms"]["templates"]["bilibili"]["items"]
    assert items["search_order"]["options"] == ["totalrank", "click", "pubdate"]
    assert items["search_order"]["default"] == "totalrank"
    assert items["music_only"]["type"] == "bool"
    assert items["music_only"]["default"] is True
    assert items["compat_mp4"]["type"] == "bool"
    assert items["compat_mp4"]["default"] is False


def test_bilibili_search_order_alias_and_fallback(tmp_path: Path) -> None:
    assert BilibiliMusic(_cfg(tmp_path, search_order="最多播放"))._search_order == "click"
    assert BilibiliMusic(_cfg(tmp_path, search_order="最新发布"))._search_order == "pubdate"
    assert BilibiliMusic(_cfg(tmp_path, search_order="bogus"))._search_order == "totalrank"
    assert BilibiliMusic(_cfg(tmp_path, search_order="pubdate"))._music_only is True


@pytest.mark.asyncio
async def test_fetch_songs_honors_order_and_music_only_off(tmp_path: Path, monkeypatch) -> None:
    player = BilibiliMusic(_cfg(tmp_path, search_order="最多播放", music_only=False))
    seen: dict = {}

    async def fake_api(path, params=None, **kwargs):
        seen.update(params or {})
        return {"result": []}

    monkeypatch.setattr(player, "_api", fake_api)
    assert await player.fetch_songs("晴天", 5) == []
    assert seen["order"] == "click"
    assert "tids" not in seen


@pytest.mark.asyncio
async def test_fetch_extra_compat_mp4_prefers_mp4_stream(tmp_path: Path, monkeypatch) -> None:
    player = BilibiliMusic(_cfg(tmp_path, compat_mp4=True))
    song = Song(
        id="BV1", source="bilibili",
        source_params={"bvid": "BV1", "aid": 1, "cid": 999},
    )
    calls: list[dict] = []

    async def fake_api(path, params=None, **kwargs):
        calls.append(dict(params or {}))
        assert "playurl" in path
        return {"durl": [{"url": "https://cdn.example.com/video.mp4"}]}

    monkeypatch.setattr(player, "_api", fake_api)
    result = await player.fetch_extra(song)
    assert result.audio_url == "https://cdn.example.com/video.mp4"
    assert result.quality == "MP4"
    assert len(calls) == 1
    assert calls[0]["fnval"] == 1
    assert calls[0]["platform"] == "html5"


@pytest.mark.asyncio
async def test_fetch_extra_compat_mp4_falls_back_to_dash(tmp_path: Path, monkeypatch) -> None:
    player = BilibiliMusic(_cfg(tmp_path, compat_mp4=True))
    song = Song(
        id="BV1", source="bilibili",
        source_params={"bvid": "BV1", "aid": 1, "cid": 999},
    )
    modes: list[int] = []

    async def fake_api(path, params=None, **kwargs):
        fnval = int((params or {}).get("fnval") or 0)
        modes.append(fnval)
        if fnval == 1:
            return {"durl": []}
        return {"dash": {"audio": [
            {"id": 30216, "baseUrl": "u64"},
            {"id": 30280, "baseUrl": "u192"},
        ]}}

    monkeypatch.setattr(player, "_api", fake_api)
    result = await player.fetch_extra(song)
    assert result.audio_url == "u192"
    assert result.quality == "192K"
    assert modes == [1, 4048]
