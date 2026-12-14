"""控制台相关逻辑的离线用例：运行指标与数据库统计。"""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.model import Song
from core.music_store import MusicStore
from core.source_probe import SourceProbe
from core.telemetry import Telemetry
from core.web_controller import WebController


def test_telemetry_aggregates_outcomes_and_latency():
    meter = Telemetry()
    meter.record("search", ok=True, platform="netease", query="晴天", ms=300)
    meter.record("search", ok=False, platform="netease", query="夜曲", ms=900)
    meter.record("resolve", ok=True, platform="qqmusic", query="夜曲", ms=120)

    summary = meter.summary()
    assert summary["total"] == 3
    assert summary["failed"] == 1
    assert summary["today"] == 3
    assert summary["avg_ms"] == 440

    kinds = {item["kind"]: item for item in summary["kinds"]}
    assert kinds["search"]["total"] == 2
    assert kinds["search"]["failed"] == 1
    assert kinds["search"]["avg_ms"] == 600
    assert kinds["search"]["p95_ms"] == 900
    assert kinds["resolve"]["avg_ms"] == 120
    assert summary["platforms"][0] == {"platform": "netease", "requests": 1}


def test_telemetry_filters_and_clears_events():
    meter = Telemetry()
    meter.record("search", ok=True, platform="netease", query="晴天")
    meter.record("send", ok=False, platform="kugou", query="夜曲", detail="全部发送方式失败")

    newest = meter.events(limit=1)
    assert newest[0]["kind"] == "send"

    failed = meter.events(ok=False)
    assert [event["kind"] for event in failed] == ["send"]
    assert meter.events(kind="search")[0]["query"] == "晴天"

    meter.clear()
    assert meter.events() == []
    assert meter.summary()["total"] == 0


def test_telemetry_truncates_long_fields():
    meter = Telemetry()
    meter.record(
        "search",
        platform="p" * 60,
        query="q" * 200,
        detail="d" * 400,
    )
    event = meter.events()[0]
    assert len(event["platform"]) == 24
    assert len(event["query"]) == 80
    assert len(event["detail"]) == 120


@pytest.mark.asyncio
async def test_store_stats_activity_and_usage(tmp_path: Path):
    store = MusicStore(tmp_path / "music.db")
    await store.initialize()
    song = Song(id="100", name="晴天", artists="周杰伦", source="netease")
    await store.record_play("netease", song)
    await store.record_play("netease", song)
    await store.save_song("qqmusic", Song(id="9", name="夜曲", source="qqmusic"))

    stats = await store.stats()
    assert stats == {
        "songs": 2,
        "history": 1,
        "favorites": 0,
        "playlists": 0,
        "plays": 2,
    }

    activity = await store.play_activity(days=3)
    assert len(activity) == 3
    assert activity[-1]["plays"] == 2
    assert activity[-1]["songs"] == 1
    assert all(day["plays"] == 0 for day in activity[:-1])

    usage = await store.source_usage()
    assert usage == [{"source": "netease", "songs": 1, "plays": 2}]


@pytest.mark.asyncio
async def test_vacuum_keeps_rows(tmp_path: Path):
    store = MusicStore(tmp_path / "music.db")
    await store.initialize()
    await store.record_play("netease", Song(id="1", name="晴天", source="netease"))

    freed = await store.vacuum()
    assert freed >= 0
    assert (await store.stats())["history"] == 1


class _Players(dict):
    """模拟 ConfigNodeContainer：既支持 keys() 也支持属性访问。"""

    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name) from None


def _players_node(name: str, priority: int, quality: str = "320k"):
    return _Players(
        {
            name: SimpleNamespace(
                priority=priority, quality=quality, trigger_words=[f"{name}点歌"]
            )
        }
    )


class _Players(dict):
    """模拟 ConfigNodeContainer：既支持 keys() 也支持属性访问。"""

    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name) from None


def _players_node(name: str, priority: int, quality: str = "320k"):
    return _Players(
        {
            name: SimpleNamespace(
                priority=priority, quality=quality, trigger_words=[f"{name}点歌"]
            )
        }
    )


def _fake_player(name: str, priority: int):
    """最小可用的音源替身，覆盖总览需要的属性。"""
    return SimpleNamespace(
        platform=SimpleNamespace(name=name, display_name=name.upper()),
        platform_cfg=SimpleNamespace(
            priority=priority, quality="320k", trigger_words=[f"{name}点歌"]
        ),
        is_logged_in=lambda: False,
        supports_playlist_import=False,
        supported_audio_qualities=("320k", "flac"),
    )


@pytest.mark.asyncio
async def test_console_overview_builds_prefixes(tmp_path: Path, monkeypatch):
    """总览接口要把触发词列表展开成 prefix 字典，不能当成映射使用。"""
    from core import web_controller

    store = MusicStore(tmp_path / "music.db")
    await store.initialize()
    await store.record_play("netease", Song(id="1", name="晴天", source="netease"))
    monkeypatch.setattr(web_controller, "find_ffmpeg", lambda *_: "")

    controller = WebController.__new__(WebController)
    controller.cfg = SimpleNamespace(
        data_dir=tmp_path,
        db_path=tmp_path / "music.db",
        font_path=tmp_path / "missing.ttf",
        send_config=SimpleNamespace(send_modes=["voice"], ffmpeg_path=""),
        search_config=SimpleNamespace(select_modes=["button"]),
        song_prefix_routes=lambda: [("点歌", None), ("网易点歌", "wy")],
        players=_players_node("netease", 1),
    )
    controller.store = store
    controller.music_service = SimpleNamespace(
        telemetry=Telemetry(),
        get_players_by_priority=lambda: [_fake_player("netease", 1)],
        get_player=lambda name: _fake_player("netease", 1) if name == "netease" else None,
        player_class=lambda name: None,
    )
    controller._started_at = time.time()
    controller._version = "v0.0.0-test"
    controller._lx_probe = SourceProbe(tmp_path)
    controller._lx_probe_task = None

    response = await controller.console_overview()
    payload = response["payload"]

    assert payload["config"]["prefixes"] == [
        {"prefix": "点歌", "sub_source": ""},
        {"prefix": "网易点歌", "sub_source": "wy"},
    ]
    assert payload["system"]["version"] == "v0.0.0-test"
    assert payload["system"]["font"] is False
    assert payload["storage"]["plays"] == 1
    assert payload["sources"][0]["qualities"] == [
        {"value": "320k", "label": "320kbps"},
        {"value": "flac", "label": "FLAC"},
    ]
    assert payload["activity"][-1]["plays"] == 1
    assert payload["lx"] == {}


@pytest.mark.asyncio
async def test_console_overview_describes_lx_source(tmp_path: Path, monkeypatch):
    """总览要把内置音源的服务地址与本地导入列表一并返回。"""
    from core import web_controller

    store = MusicStore(tmp_path / "music.db")
    await store.initialize()
    monkeypatch.setattr(web_controller, "find_ffmpeg", lambda *_: "")

    lx_player = SimpleNamespace(
        platform=SimpleNamespace(name="lx", display_name="LX Music"),
        platform_cfg=SimpleNamespace(priority=1, quality="flac", trigger_words=[]),
        is_logged_in=lambda: False,
        supports_playlist_import=False,
        supported_audio_qualities=("128k", "flac"),
        describe_source=lambda: {
            "origin": "local",
            "name": "示例音源",
            "api_base": "https://music.example.com",
            "card_key": "ABCD••••••5678",
            "platforms": ["wy"],
            "subscription": False,
            "builtin": "hyw_1_3_1",
            "pending": False,
            "items": [],
        }
    )
    controller = WebController.__new__(WebController)
    controller.cfg = SimpleNamespace(
        data_dir=tmp_path,
        db_path=tmp_path / "music.db",
        font_path=tmp_path / "missing.ttf",
        send_config=SimpleNamespace(send_modes=["voice"], ffmpeg_path=""),
        search_config=SimpleNamespace(select_modes=["button"]),
        song_prefix_routes=lambda: [("点歌", None)],
        players=_players_node("lx", 1, "flac"),
    )
    controller.store = store
    controller.music_service = SimpleNamespace(
        telemetry=Telemetry(),
        get_players_by_priority=lambda: [],
        get_player=lambda name: lx_player if name == "lx" else None,
        player_class=lambda name: None,
    )
    controller._started_at = time.time()
    controller._version = "v0.0.0-test"
    controller._lx_probe = SourceProbe(tmp_path)
    controller._lx_probe_task = None
    controller._lx_probe = SourceProbe(tmp_path)
    controller._lx_probe_task = None

    payload = (await controller.console_overview())["payload"]

    assert payload["lx"]["origin"] == "local"
    assert payload["lx"]["api_base"] == "https://music.example.com"
    assert payload["lx"]["items"] == []
