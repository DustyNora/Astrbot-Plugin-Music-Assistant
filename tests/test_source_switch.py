"""运行时智能切换音源的离线用例（不走真实发送链路）。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from core.model import Song
from core.sender import MusicSender


def _player(name: str, display: str):
    return SimpleNamespace(platform=SimpleNamespace(name=name, display_name=display))


def _event(sent: list[str]):
    class _Event:
        def plain_result(self, text: str) -> str:
            return text

        async def send(self, message) -> None:
            sent.append(message)

    return _Event()


def _sender(players, found_map, send_results, send_log) -> MusicSender:
    """构造只够 _switch_source_and_send 用的最小 sender。

    found_map: 平台名 -> 是否能搜到歌（None 表示平台不在列表）。
    send_results: 平台名 -> fake send_song 的返回值。
    """
    sender = object.__new__(MusicSender)

    async def fake_send_song(event, player, song, modes=None, selection_id=None, _switched=False):
        send_log.append((player.platform.name, song.id, _switched))
        return send_results[player.platform.name]

    sender.send_song = fake_send_song  # type: ignore[method-assign]
    sender.music_service = SimpleNamespace(
        get_players_by_priority=lambda: players,
        search_songs=_make_search(found_map),
    )
    return sender


def _make_search(found_map):
    async def search(keyword, *, platform, limit, fallback, require_match):
        from core.music_service import SearchResult

        found = found_map.get(platform)
        songs = [Song(id="1", source=platform, name="珊瑚海", artists="周杰伦")] if found else []
        return SearchResult(songs=songs)

    return search


@pytest.mark.asyncio
async def test_switch_source_sends_via_next_priority():
    """主音源送不出时，按优先级到下一个音源搜同名歌并送达，且提示切换。"""
    primary = _player("lx", "LX")
    backup = _player("netease", "网易云")
    send_log: list[tuple[str, str, bool]] = []
    sent: list[str] = []
    sender = _sender(
        [primary, backup],
        {"lx": False, "netease": True},
        {"netease": (True, False)},
        send_log,
    )
    song = Song(id="1", source="lx", name="珊瑚海", artists="周杰伦")

    result = await sender._switch_source_and_send(
        _event(sent), primary, song, ["record_local"], None
    )

    assert result == (True, False)
    assert send_log == [("netease", "1", True)]  # 不再撞主音源，且标记 _switched
    assert sent and "已自动切换音源：网易云" in sent[0]


@pytest.mark.asyncio
async def test_switch_source_returns_none_when_all_fail():
    """所有音源都送不出时返回 None，交回原失败流程。"""
    players = [_player("lx", "LX"), _player("netease", "网易云")]
    send_log: list[tuple[str, str, bool]] = []
    sent: list[str] = []
    sender = _sender(
        players,
        {"lx": False, "netease": True},
        {"netease": (False, False)},
        send_log,
    )
    song = Song(id="1", source="lx", name="珊瑚海", artists="周杰伦")

    result = await sender._switch_source_and_send(
        _event(sent), players[0], song, ["record_local"], None
    )

    assert result is None
    assert sent == []  # 失败提示交给调用方，不在切换里重复发


@pytest.mark.asyncio
async def test_switch_source_skips_source_without_match():
    """备用音源搜不到同名歌时跳过它，不会发起发送。"""
    players = [_player("lx", "LX"), _player("netease", "网易云")]
    send_log: list[tuple[str, str, bool]] = []
    sender = _sender(
        players,
        {"lx": False, "netease": None},
        {"netease": (True, False)},
        send_log,
    )
    song = Song(id="1", source="lx", name="珊瑚海", artists="周杰伦")

    result = await sender._switch_source_and_send(
        _event([]), players[0], song, ["record_local"], None
    )

    assert result is None
    assert send_log == []
