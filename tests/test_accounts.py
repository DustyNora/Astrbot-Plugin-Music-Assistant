"""账号音源相关逻辑的离线用例（不发起网络请求）。"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrbot.core.config.astrbot_config import AstrBotConfig
from core.config import MusicPlayerConfig, PluginConfig
from core.platform.base import BaseMusicPlayer
from core.platform.netease import NetEaseMusic
from core.platform.qqmusic import QQMusic

PLUGIN_DIR = Path(__file__).resolve().parents[1]


def _schema_defaults(section: str) -> dict:
    schema = json.loads((PLUGIN_DIR / "_conf_schema.json").read_text(encoding="utf-8-sig"))
    return {
        key: field["default"]
        for key, field in schema[section]["items"].items()
        if "default" in field
    }


def _player_config(**settings) -> SimpleNamespace:
    item = {"__template_key": "netease", "enable": True, "priority": 2}
    item.update(settings)
    return SimpleNamespace(
        players=MusicPlayerConfig([item]), temp_dir=PLUGIN_DIR / ".test-tmp"
    )


def test_parse_cookies_accepts_multiline_header():
    cookies = BaseMusicPlayer.parse_cookies("MUSIC_U=abc; __csrf=def\n OS=pc ; ")
    assert cookies == {"MUSIC_U": "abc", "__csrf": "def", "OS": "pc"}


@pytest.mark.parametrize(
    ("reference", "expected"),
    [
        ("29789374", "29789374"),
        ("https://music.163.com/playlist?id=888&userid=9", "888"),
        ("https://music.163.com/#/playlist?id=12345", "12345"),
        ("https://y.music.163.com/m/playlist?id=666", "666"),
        ("https://music.163.com/playlist/777/abc/?userid=1", "777"),
        ("not-a-playlist", ""),
    ],
)
def test_netease_playlist_id(reference, expected):
    assert NetEaseMusic._playlist_id(reference) == expected


def test_netease_quality_chain_and_login_state():
    anonymous = NetEaseMusic(_player_config(cookies="", quality="exhigh"))
    assert anonymous.is_logged_in() is False
    assert anonymous._quality_chain() == ["exhigh", "higher", "standard"]

    logged_in = NetEaseMusic(
        _player_config(cookies="MUSIC_U=token; __csrf=csrf", quality="lossless")
    )
    assert logged_in.is_logged_in() is True
    assert logged_in._quality_chain() == [
        "lossless",
        "exhigh",
        "higher",
        "standard",
    ]
    assert NetEaseMusic._encode_type("lossless") == "flac"
    assert NetEaseMusic._encode_type("exhigh") == "mp3"


def test_netease_extract_songs_handles_nested_payloads():
    player = NetEaseMusic(_player_config())
    payload = {
        "data": {
            "dailySongs": [
                {
                    "id": 1,
                    "name": "晴天",
                    "ar": [{"name": "周杰伦"}],
                    "al": {"picUrl": "https://img"},
                    "dt": 269000,
                }
            ]
        }
    }
    songs = player._extract_songs(payload)
    assert [song.id for song in songs] == ["1"]
    assert songs[0].artists == "周杰伦"
    assert songs[0].duration == 269000


def _qq_config(**settings) -> SimpleNamespace:
    item = {"__template_key": "qqmusic", "enable": True, "priority": 3}
    item.update(settings)
    return SimpleNamespace(
        players=MusicPlayerConfig([item]), temp_dir=PLUGIN_DIR / ".test-tmp"
    )


def test_qq_uin_and_login_state_from_cookie():
    anonymous = QQMusic(_qq_config(cookies="", uin=""))
    assert anonymous.is_logged_in() is False
    assert anonymous._uin() == ""

    logged_in = QQMusic(
        _qq_config(cookies="qm_keyst=key; uin=o1234567890", uin="", quality="exhigh")
    )
    assert logged_in._uin() == "1234567890"
    assert logged_in.is_logged_in() is True
    assert logged_in._quality_chain() == ["exhigh", "standard"]


def test_qq_quality_chain_defaults_to_lossless():
    player = QQMusic(_qq_config(cookies="qm_keyst=key; uin=1", uin="1"))
    assert player._quality_chain() == ["lossless", "exhigh", "standard"]
    assert player._quality_chain("standard") == ["standard"]


def _plugin_config(platforms):
    config = {
        "listening_room_url": "https://example.com",
        "search_config": _schema_defaults("search_config"),
        "send_config": _schema_defaults("send_config"),
        "lx_settings": _schema_defaults("lx_settings"),
    }
    if platforms is not None:
        config["platforms"] = platforms
    return PluginConfig(AstrBotConfig(config), None)


def test_platforms_default_to_disabled_and_only_lx_is_enabled():
    cfg = _plugin_config(None)
    assert cfg.players.enabled_platforms() == ["lx"]
    assert cfg.players.platforms() == [
        "lx",
        "netease",
        "qqmusic",
        "kugou",
        "kuwo",
        "bilibili",
    ]
    assert [item["__template_key"] for item in cfg.platforms] == [
        "netease",
        "qqmusic",
        "kugou",
        "kuwo",
        "bilibili",
    ]
    assert all(item["enable"] is False for item in cfg.platforms)


def test_enabled_platforms_join_players_and_duplicates_are_dropped():
    cfg = _plugin_config(
        [
            {"__template_key": "netease", "enable": True, "priority": 4, "cookies": ""},
            {"__template_key": "netease", "enable": True, "priority": 9, "cookies": ""},
            {"__template_key": "qqmusic", "enable": False, "priority": 5},
            {"__template_key": "legacy", "enable": True, "priority": 6},
        ]
    )
    assert cfg.players.enabled_platforms() == ["lx", "netease"]
    assert cfg.players.platforms() == ["lx", "netease", "qqmusic"]
    assert cfg.players.lx.priority == 1
    assert cfg.players.netease.priority == 4


def test_netease_full_quality_chain_and_dolby_encoding():
    player = NetEaseMusic(_player_config(quality="dolby"))
    assert player._level == "dolby"
    chain = player._quality_chain()
    assert chain[0] == "dolby"
    assert chain[-1] == "standard"
    assert {"vivid", "jymaster", "sky", "jyeffect", "hires"}.issubset(chain)
    assert NetEaseMusic._encode_type("dolby") == "mp4"
    assert NetEaseMusic._encode_type("vivid") == "flac"


@pytest.mark.parametrize(
    ("reference", "kind", "expected"),
    [
        ("https://music.163.com/album?id=12345", "album", "12345"),
        ("https://music.163.com/#/album?id=678", "album", "678"),
        ("https://y.music.163.com/m/album/999", "album", "999"),
        ("https://music.163.com/song?id=456", "album", ""),
        ("https://music.163.com/playlist?id=111", "playlist", "111"),
    ],
)
def test_netease_resource_id(reference, kind, expected):
    assert NetEaseMusic._resource_id(reference, kind) == expected


def test_netease_link_kind_detects_album():
    assert NetEaseMusic._link_kind("https://music.163.com/album?id=1") == "album"
    assert NetEaseMusic._link_kind("https://music.163.com/playlist?id=1") == "playlist"
    assert NetEaseMusic._link_kind("12345") == ""


def test_netease_encrypted_cover_url():
    player = NetEaseMusic(_player_config())
    url = player.encrypted_cover_url(123456)
    assert url and url.startswith("https://p3.music.126.net/")
    assert url.endswith("/123456.jpg?param=300y300")
    assert player.encrypted_cover_url(None) is None

