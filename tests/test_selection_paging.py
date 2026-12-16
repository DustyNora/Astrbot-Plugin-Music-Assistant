"""歌曲选择翻页的离线测试（不联网）。"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

from core.model import Song
from core.sender import SELECT_PAGE_SIZE, MusicSender, parse_page_command


def _songs(count: int) -> list[Song]:
    return [Song(name=f"歌{i}", artists="歌手", id=str(i)) for i in range(1, count + 1)]


def _sender() -> MusicSender:
    sender = MusicSender.__new__(MusicSender)
    sender.cfg = SimpleNamespace(search_config=SimpleNamespace(timeout=20))
    return sender


def _indexes(text: str) -> set[str]:
    return {line.split(". ")[0] for line in text.splitlines() if ". " in line}


def test_page_count() -> None:
    assert MusicSender._page_count(0) == 1
    assert MusicSender._page_count(SELECT_PAGE_SIZE) == 1
    assert MusicSender._page_count(SELECT_PAGE_SIZE + 1) == 2
    assert MusicSender._page_count(SELECT_PAGE_SIZE * 2 + 1) == 3


def test_parse_page_command() -> None:
    for cmd in ("下一页", "下页", "next", "n", "+"):
        assert parse_page_command(cmd) == 1
    for cmd in ("上一页", "上页", "prev", "p", "-"):
        assert parse_page_command(cmd) == -1
    assert parse_page_command("2") is None
    assert parse_page_command("随便") is None
    assert parse_page_command("") is None


@pytest.mark.asyncio
async def test_text_selection_pages_by_size(monkeypatch) -> None:
    """文本选择只显示当前页，序号连续，带页码与翻页提示。"""
    sender = _sender()
    captured: list[str] = []

    async def fake_send_selection(event, text, *, track=True):
        captured.append(text)
        return None

    monkeypatch.setattr(sender, "send_selection", fake_send_selection)
    songs = _songs(SELECT_PAGE_SIZE * 2 + 3)
    event = SimpleNamespace()
    pages = sender._page_count(len(songs))

    for page in range(pages):
        await sender._send_song_selection_text(event, songs, None, page=page)

    for page, text in enumerate(captured):
        start = page * SELECT_PAGE_SIZE + 1
        expected = {
            str(i)
            for i in range(start, min(start + SELECT_PAGE_SIZE, len(songs) + 1))
        }
        assert f"第 {page + 1}/{pages} 页" in text
        assert _indexes(text) == expected

    # 首页有「下一页」提示、没有「上一页」；末页反之
    assert "下一页" in captured[0] and "上一页" not in captured[0]
    assert "上一页" in captured[-1] and "下一页" not in captured[-1]
    assert "回复序号选歌" in captured[0]


@pytest.mark.asyncio
async def test_button_selection_has_nav_buttons(monkeypatch) -> None:
    """多页时按钮选择带上一页/下一页导航，序号全局连续。"""
    sender = _sender()

    class FakeButton:
        def __init__(self, id, label, action=None):
            self.id = id
            self.label = label
            self.action = action

        @staticmethod
        def CallbackAction(*, data):
            return SimpleNamespace(data=data)

    class FakeActionRow:
        def __init__(self, buttons, action_timeout=None):
            self.buttons = buttons
            self.action_timeout = action_timeout

    class FakeChain:
        def __init__(self, chain):
            self.chain = chain

    monkeypatch.setattr("core.sender.Button", FakeButton)
    monkeypatch.setattr("core.sender.ActionRow", FakeActionRow)
    monkeypatch.setattr("core.sender.Plain", lambda text: SimpleNamespace(text=text))
    monkeypatch.setattr("core.sender.MessageChain", FakeChain)

    chains: list = []

    async def fake_portable(event, chain):
        chains.append(chain)
        return "msg-id"

    monkeypatch.setattr(sender, "_send_portable_selection", fake_portable)
    songs = _songs(SELECT_PAGE_SIZE * 2 + 3)
    event = SimpleNamespace()
    pages = sender._page_count(len(songs))

    def nav_ids(chain) -> list[str]:
        rows = [c for c in chain.chain if isinstance(c, FakeActionRow)]
        return [b.id for row in rows for b in row.buttons if b.id.startswith("music_page")]

    await sender._send_selection_button_row(event, songs, None, "sel", page=0)
    assert nav_ids(chains[-1]) == ["music_page_next"]

    await sender._send_selection_button_row(event, songs, None, "sel", page=1)
    assert nav_ids(chains[-1]) == ["music_page_prev", "music_page_next"]

    mid_rows = [c for c in chains[-1].chain if isinstance(c, FakeActionRow)]
    song_buttons = [
        b for row in mid_rows for b in row.buttons if b.id.startswith("music_select_")
    ]
    assert song_buttons[0].label == str(SELECT_PAGE_SIZE + 1)  # 全局序号连续

    await sender._send_selection_button_row(event, songs, None, "sel", page=pages - 1)
    assert nav_ids(chains[-1]) == ["music_page_prev"]


@pytest.mark.asyncio
async def test_step_selection_page(monkeypatch) -> None:
    """文字翻页按增量移动，边界处不翻。"""
    sender = _sender()
    songs = _songs(SELECT_PAGE_SIZE + 1)  # 正好 2 页
    event = SimpleNamespace(unified_msg_origin="origin", get_sender_id=lambda: "user")
    context = {
        "event": event,
        "songs": songs,
        "player": None,
        "page": 0,
        "mode": "text",
        "message_id": "m",
        "handled": False,
        "expires_at": time.monotonic() + 60,
    }
    sender._selection_contexts = {"sel": context}
    sender._selection_active = {"origin:user": "sel"}
    sender._selection_timers = {}
    pages_drawn: list[int] = []

    async def fake_goto(ev, sid, page):
        pages_drawn.append(page)
        context["page"] = page

    monkeypatch.setattr(sender, "_goto_selection_page", fake_goto)

    assert await sender.step_selection_page(event, "sel", 1) is True
    assert pages_drawn[-1] == 1
    assert await sender.step_selection_page(event, "sel", 1) is False  # 末页边界
    assert await sender.step_selection_page(event, "sel", -1) is True
    assert pages_drawn[-1] == 0
    assert await sender.step_selection_page(event, "sel", -1) is False  # 首页边界


@pytest.mark.asyncio
async def test_goto_page_updates_context_and_redraws(monkeypatch) -> None:
    """翻页回调更新页码、撤回旧消息、重发目标页并重置计时。"""
    sender = _sender()
    songs = _songs(SELECT_PAGE_SIZE * 2 + 3)
    event = SimpleNamespace(unified_msg_origin="origin", get_sender_id=lambda: "user")
    context = {
        "event": event,
        "songs": songs,
        "player": None,
        "page": 0,
        "mode": "button",
        "message_id": "old-id",
        "handled": False,
        "expires_at": time.monotonic() + 60,
    }
    sender._selection_contexts = {"sel": context}
    sender._selection_active = {"origin:user": "sel"}
    # 按钮模式预设一个计时器，翻页后应被替换
    sender._selection_timers = {"sel": asyncio.create_task(asyncio.sleep(60))}

    recalled: list = []
    drawn: list = []

    async def fake_recall(ev, message_id):
        recalled.append(message_id)

    async def fake_button(ev, all_songs, player, selection_id, page):
        drawn.append(page)
        return "new-id"

    monkeypatch.setattr(sender, "_recall_selection_message", fake_recall)
    monkeypatch.setattr(sender, "_send_selection_button_row", fake_button)

    target = sender._page_count(len(songs)) - 1
    await sender._goto_selection_page(event, "sel", target)

    assert recalled == ["old-id"]
    assert drawn == [target]
    assert context["page"] == target
    assert context["message_id"] == "new-id"
    assert context["expires_at"] > 0
    assert "sel" in sender._selection_timers

    for task in sender._selection_timers.values():
        task.cancel()
    await asyncio.gather(*sender._selection_timers.values(), return_exceptions=True)
