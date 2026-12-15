"""扫码登录后启用平台与各平台每日推荐的离线用例。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrbot.core.config.astrbot_config import AstrBotConfig
from astrbot.core.star.context import Context
from core.config import MusicPlayerConfig, PluginConfig
from core.music_service import MusicService
from core.platform.base import BaseMusicPlayer
from core.platform.netease import NetEaseMusic
from core.platform.qqmusic import QQMusic

PLUGIN_DIR = Path(__file__).resolve().parents[1]


def _player_config(name: str, **settings):
    item = {"__template_key": name, "enable": True, "priority": 2}
    item.update(settings)
    return SimpleNamespace(
        players=MusicPlayerConfig([item]), temp_dir=PLUGIN_DIR / ".test-tmp"
    )


def test_qq_daily_songs_parses_recommend_feed(monkeypatch):
    player = QQMusic(
        _player_config("qqmusic", cookies="qm_keyst=key", uin="123", quality="320k")
    )
    monkeypatch.setattr(player, "_uin", lambda: "123")
    monkeypatch.setattr(player, "_get_cookie", lambda: "qm_keyst=key")

    feed = {
        "req": {
            "code": 0,
            "data": {
                "v_novel_list": [
                    {
                        "id": "1",
                        "mid": "mid-aaa",
                        "name": "晴天",
                        "singer": [{"name": "周杰伦"}],
                        "album": {"mid": "alb1"},
                        "interval": 269,
                    },
                    {
                        "id": "2",
                        "songmid": "mid-bbb",
                        "name": "稻香",
                        "singer": [{"name": "周杰伦"}],
                    },
                ]
            },
        }
    }

    async def fake_post(body, cookie):
        assert body["req"]["method"] == "get_recommend_feed"
        return feed

    monkeypatch.setattr(player, "_post_musicu", fake_post)
    songs = asyncio.run(player.daily_songs(limit=10))
    assert [song.note for song in songs] == ["mid-aaa", "mid-bbb"]
    assert songs[0].name == "晴天"
    assert songs[0].artists == "周杰伦"
    assert songs[0].duration == 269000


def test_qq_daily_songs_raises_when_not_logged_in():
    player = QQMusic(_player_config("qqmusic", cookies="", uin=""))
    with pytest.raises(RuntimeError, match="未登录"):
        asyncio.run(player.daily_songs())


def test_netease_supports_daily_songs():
    player = NetEaseMusic(
        _player_config("netease", cookies="MUSIC_U=token", quality="flac")
    )
    assert player.is_logged_in() is True
    # 基类默认抛 NotImplementedError；网易云必须覆盖它。
    assert type(player).daily_songs is not BaseMusicPlayer.daily_songs


def _full_config(platforms):
    import json

    schema = json.loads((PLUGIN_DIR / "_conf_schema.json").read_text(encoding="utf-8-sig"))
    data = {
        key: field.get("default")
        for key, field in schema.items()
        if "default" in field and field.get("type") == "string"
    }
    data.update(
        {
            "search_config": {
                key: field.get("default")
                for key, field in schema["search_config"]["items"].items()
                if "default" in field
            },
            "send_config": {
                key: field.get("default")
                for key, field in schema["send_config"]["items"].items()
                if "default" in field
            },
            "lx_settings": {
                key: field.get("default")
                for key, field in schema["lx_settings"]["items"].items()
                if "default" in field
            },
            "platforms": platforms,
        }
    )
    return PluginConfig(AstrBotConfig(data), Context())


@pytest.mark.asyncio
async def test_login_success_enables_and_persists_platform(monkeypatch):
    """扫码登录成功后自动启用平台，并让 account 命令能看到已登录播放器。"""
    cfg = _full_config(
        [
            {"__template_key": "qqmusic", "enable": False, "priority": 3},
            {"__template_key": "netease", "enable": False, "priority": 4},
        ]
    )
    service = MusicService(cfg)

    saved: list[int] = []
    monkeypatch.setattr(cfg, "save_config", lambda: saved.append(1))

    class FakeLogin:
        async def start(self, on_qr, on_message):
            await on_message("QQ 音乐登录成功，Cookie已写入配置。QQ：123")

    monkeypatch.setitem(
        service._login_providers, "qqmusic", ("QQ 音乐", FakeLogin())
    )

    messages: list[str] = []

    async def on_qr(_image):
        pass

    async def on_message(text):
        messages.append(text)

    await service.start_login("qqmusic", on_qr, on_message)

    assert messages == ["QQ 音乐登录成功，Cookie已写入配置。QQ：123"]
    assert cfg.players.qqmusic.enable is True
    assert cfg.players.netease.enable is False
    assert saved  # 启用状态已持久化
    assert any(p.platform.name == "qqmusic" for p in service.players)


def test_netease_collect_cookies_from_nested_body():
    """803 响应里 MUSIC_U 可能藏在嵌套的 JSON 字符串字段中。"""
    from core.platform.netease_login import NetEaseLogin

    class H:
        def getall(self, name, default):
            return []

    class S:
        class Jar:
            def filter_cookies(self, url):
                return {}

        cookie_jar = Jar()

    body = {
        "code": 803,
        "data": {"result": {"cookie": "MUSIC_U=nested-token; __csrf=c1; os=pc"}},
    }
    cookies = NetEaseLogin._collect_cookies(S(), H(), body)
    assert cookies.get("MUSIC_U") == "nested-token"
    assert cookies.get("__csrf") == "c1"


@pytest.mark.asyncio
async def test_netease_803_without_cookie_sends_clear_message():
    """扫码确认但拿不到凭证时，给出明确提示而不是笼统失败。"""
    from core.platform.netease_login import NetEaseLogin

    class Node:
        def __init__(self):
            self.cookies = ""
            self.enable = False

    class Cfg:
        def __init__(self):
            self.players = SimpleNamespace(netease=Node())
            self.saves = 0

        def save_config(self):
            self.saves += 1

    login = NetEaseLogin(Cfg())
    states = [{"code": 803, "nickname": "测试"}]

    async def fake_get_json(session, url, params):
        class H:
            def getall(self, n, d):
                return []

        return states[0], H()

    login._get_json = fake_get_json

    class Sess:
        class Jar:
            def filter_cookies(self, url):
                return {}

        cookie_jar = Jar()

        async def close(self):
            pass

    msgs: list[str] = []

    async def on_msg(m):
        msgs.append(m)

    await login._poll_login(on_msg, Sess(), "fakekey")
    assert msgs and "已扫码确认" in msgs[0]
    assert "登录凭证" in msgs[0]


@pytest.mark.asyncio
async def test_netease_raw_text_with_music_u_counts_as_success():
    """服务端用非标准 code 但已下发 MUSIC_U 时，也要判定登录成功。"""
    from core.platform.netease_login import NetEaseLogin

    class Node:
        def __init__(self):
            self.cookies = ""
            self.enable = False

    class Cfg:
        def __init__(self):
            self.players = SimpleNamespace(netease=Node())
            self.saves = 0

        def save_config(self):
            self.saves += 1

    cfg = Cfg()
    login = NetEaseLogin(cfg)

    async def fake_get_json(session, url, params):
        class H:
            def getall(self, n, d):
                return []

        return {
            "code": 200,
            "cookie": "MUSIC_U=raw-token; __csrf=c2",
            "__raw_text": '{"code":200,"cookie":"MUSIC_U=raw-token; __csrf=c2"}',
        }, H()

    login._get_json = fake_get_json

    class Sess:
        class Jar:
            def filter_cookies(self, url):
                return {}

        cookie_jar = Jar()

        async def close(self):
            pass

    msgs: list[str] = []

    async def on_msg(m):
        msgs.append(m)

    await login._poll_login(on_msg, Sess(), "fakekey")
    assert msgs and "登录成功" in msgs[0]
    assert "MUSIC_U=raw-token" in cfg.players.netease.cookies



@pytest.mark.asyncio
async def test_daily_songs_specified_platform_uses_only_that_player():
    """指定平台时只走该平台，不带参数才按优先级找第一个可用。"""
    from core.music_service import MusicService

    class Player:
        def __init__(self, name, display, songs_ok=True, priority=2):
            from core.model import Platform
            self.platform = Platform(name=name, display_name=display)
            self.platform_cfg = SimpleNamespace(priority=priority)
            self._songs_ok = songs_ok
            self.calls = 0

        def is_logged_in(self):
            return True

        async def daily_songs(self, limit):
            self.calls += 1
            if not self._songs_ok:
                raise RuntimeError("接口失败")
            from core.model import Song
            return [Song(id="1", source=self.platform.name, name="歌")]

    service = MusicService.__new__(MusicService)
    qq = Player("qqmusic", "QQ 音乐", songs_ok=False, priority=2)
    netease = Player("netease", "网易云音乐", priority=3)
    service.players = [qq, netease]

    # 指定网易云：只调网易云，不碰 QQ
    player, songs = await service.daily_songs("netease")
    assert player is netease and songs
    assert netease.calls == 1 and qq.calls == 0

    # 不指定：按优先级 QQ 先失败，再回退网易云
    netease.calls = 0
    qq.calls = 0
    player, songs = await service.daily_songs()
    assert player is netease and songs
    assert qq.calls == 1 and netease.calls == 1
