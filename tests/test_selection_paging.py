"""歌曲选择翻页的离线测试（不联网）。"""

from __future__ import annotations

import asyncio
import re
import time
from types import SimpleNamespace

import pytest

from core.model import Song
from core.sender import SELECT_PAGE_SIZE, MusicSender, parse_page_command


def _songs(count: int) -> list[Song]:
    return [Song(name=f"歌{i}", artists="歌手", id=str(i)) for i in range(1, count + 1)]


def _sender() -> MusicSender:
    sender = MusicSender.__new__(MusicSender)
    sender.cfg = SimpleNamespace(
        search_config=SimpleNamespace(timeout=20),
        send_config=SimpleNamespace(button_platforms=["qq_official", "telegram"]),
    )
    return sender


def _event(platform: str = "qq_official") -> SimpleNamespace:
    return SimpleNamespace(get_platform_name=lambda: platform)


def _indexes(text: str) -> set[str]:
    return {
        match.group(1)
        for line in text.splitlines()
        if (match := re.match(r"\*{0,2}(\d+)\.\*{0,2} ", line))
    }


def _install_components(monkeypatch) -> None:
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
        def __init__(self, chain, use_markdown_=None):
            self.chain = chain
            self.use_markdown_ = use_markdown_

    monkeypatch.setattr("core.sender.Button", FakeButton)
    monkeypatch.setattr("core.sender.ActionRow", FakeActionRow)
    monkeypatch.setattr("core.sender.Plain", lambda text: SimpleNamespace(text=text))
    monkeypatch.setattr("core.sender.MessageChain", FakeChain)


def _text_of(chain) -> str:
    return "\n".join(c.text for c in chain.chain if hasattr(c, "text"))


def _rows_of(chain) -> list:
    return [c for c in chain.chain if hasattr(c, "buttons")]


def _nav_ids(chain) -> list[str]:
    return [
        b.id
        for row in _rows_of(chain)
        for b in row.buttons
        if b.id.startswith("music_page")
    ]


def test_page_count() -> None:
    assert MusicSender._page_count(0) == 1
    assert MusicSender._page_count(SELECT_PAGE_SIZE) == 1
    assert MusicSender._page_count(SELECT_PAGE_SIZE + 1) == 2
    assert MusicSender._page_count(SELECT_PAGE_SIZE * 2 + 1) == 3


def test_selection_text_format() -> None:
    """选歌文案：标题与歌手/平台用分隔符排版，单页不显示页码行。"""
    songs = [
        Song(name="晴天", artists="周杰伦", id="1", source_params={"platform": "tx"}),
        Song(name="无歌手", id="2"),
    ]
    text, page, pages, start = MusicSender._selection_page_text(
        songs, 0, markdown=True
    )
    assert text.splitlines() == [
        "**🎵 选一首歌**",
        "**1.** 晴天 - 周杰伦 · QQ音乐",
        "**2.** 无歌手",
    ]
    plain, *_ = MusicSender._selection_page_text(songs, 0)
    assert plain.splitlines()[0] == "🎵 选一首歌"
    assert plain.splitlines()[1] == "1. 晴天 - 周杰伦 · QQ音乐"


def test_parse_page_command() -> None:
    for cmd in ("下一页", "下页", "next", "n", "+"):
        assert parse_page_command(cmd) == 1
    for cmd in ("上一页", "上页", "prev", "p", "-"):
        assert parse_page_command(cmd) == -1
    assert parse_page_command("2") is None
    assert parse_page_command("随便") is None
    assert parse_page_command("") is None


@pytest.mark.asyncio
async def test_text_selection_markdown_with_buttons(monkeypatch) -> None:
    """文本选歌走 Markdown 模式：编号列表 + 1~N 按钮 + 下一行上一页/下一页。"""
    sender = _sender()
    _install_components(monkeypatch)
    chains: list = []

    async def fake_portable(event, chain):
        chains.append(chain)
        return "msg-id"

    monkeypatch.setattr(sender, "_send_portable_selection", fake_portable)
    songs = _songs(SELECT_PAGE_SIZE * 2 + 3)
    event = _event("qq_official")
    pages = sender._page_count(len(songs))

    for page in range(pages):
        await sender._send_song_selection_text(
            event, songs, None, page=page, selection_id="sel"
        )

    for page, chain in enumerate(chains):
        assert chain.use_markdown_ is True
        text = _text_of(chain)
        start = page * SELECT_PAGE_SIZE + 1
        expected = {
            str(i)
            for i in range(start, min(start + SELECT_PAGE_SIZE, len(songs) + 1))
        }
        assert "**🎵 选一首歌**" in text
        assert f"第 {page + 1}/{pages} 页 · 共 {len(songs)} 首" in text
        assert f"**{start}.** 歌{start} - 歌手" in text
        assert _indexes(text) == expected

        rows = _rows_of(chain)
        song_buttons = [
            b for row in rows for b in row.buttons if b.id.startswith("music_select_")
        ]
        assert [b.label for b in song_buttons] == [
            str(i) for i in range(start, min(start + SELECT_PAGE_SIZE, len(songs) + 1))
        ]
        # 每行最多 5 个编号按钮，翻页按钮单独占最后一行
        assert all(len(row.buttons) <= 5 for row in rows[:-1])
        assert [b.label for b in rows[-1].buttons] == ["上一页", "下一页"]
        assert _nav_ids(chain) == ["music_page_prev", "music_page_next"]


@pytest.mark.asyncio
async def test_text_selection_fallback_without_buttons(monkeypatch) -> None:
    """不支持按钮的平台退回 Markdown 文本 + 文字翻页提示。"""
    sender = _sender()
    _install_components(monkeypatch)
    chains: list = []

    async def fake_portable(event, chain):
        chains.append(chain)
        return None

    monkeypatch.setattr(sender, "_send_portable_selection", fake_portable)
    songs = _songs(SELECT_PAGE_SIZE * 2 + 3)
    event = _event("aiocqhttp")
    pages = sender._page_count(len(songs))

    await sender._send_song_selection_text(event, songs, None, page=0, selection_id="sel")
    await sender._send_song_selection_text(
        event, songs, None, page=pages - 1, selection_id="sel"
    )

    first, last = chains
    assert first.use_markdown_ is True
    assert "**" not in _text_of(first)
    assert _rows_of(first) == []
    assert "下一页" in _text_of(first) and "上一页" not in _text_of(first)
    assert "回复序号选歌" in _text_of(first)
    assert "上一页" in _text_of(last) and "下一页" not in _text_of(last)


@pytest.mark.asyncio
async def test_text_selection_markdown_without_buttons(monkeypatch) -> None:
    """不支持按钮但支持 Markdown 的平台仍按 Markdown 排版，只去掉按钮。"""
    sender = _sender()
    sender.cfg.send_config.button_platforms = ["qq_official"]
    _install_components(monkeypatch)
    chains: list = []

    async def fake_portable(event, chain):
        chains.append(chain)
        return None

    monkeypatch.setattr(sender, "_send_portable_selection", fake_portable)
    songs = _songs(SELECT_PAGE_SIZE + 1)
    event = _event("telegram")

    await sender._send_song_selection_text(event, songs, None, page=0, selection_id="sel")

    chain = chains[-1]
    text = _text_of(chain)
    assert chain.use_markdown_ is True
    assert "**🎵 选一首歌**" in text
    assert "**1.** 歌1 - 歌手" in text
    assert _rows_of(chain) == []
    assert "回复「下一页」翻页" in text


@pytest.mark.asyncio
async def test_button_selection_has_nav_buttons(monkeypatch) -> None:
    """按钮选择同样走 Markdown 模式，序号全局连续，底部固定上一页/下一页。"""
    sender = _sender()
    _install_components(monkeypatch)
    chains: list = []

    async def fake_portable(event, chain):
        chains.append(chain)
        return "msg-id"

    monkeypatch.setattr(sender, "_send_portable_selection", fake_portable)
    songs = _songs(SELECT_PAGE_SIZE * 2 + 3)
    event = _event("qq_official")
    pages = sender._page_count(len(songs))

    for page in range(pages):
        await sender._send_selection_button_row(event, songs, None, "sel", page=page)
        chain = chains[-1]
        assert chain.use_markdown_ is True
        assert _nav_ids(chain) == ["music_page_prev", "music_page_next"]

    mid_rows = _rows_of(chains[1])
    song_buttons = [
        b for row in mid_rows for b in row.buttons if b.id.startswith("music_select_")
    ]
    assert song_buttons[0].label == str(SELECT_PAGE_SIZE + 1)  # 全局序号连续
    assert len(mid_rows) == 3  # 10 个编号按钮占两行 + 1 行翻页


@pytest.mark.asyncio
async def test_page_callback_ignores_out_of_range(monkeypatch) -> None:
    """边界页点击上一页/下一页不重发菜单。"""
    sender = _sender()
    calls: list = []

    async def fake_goto(ev, sid, page):
        calls.append(page)

    monkeypatch.setattr(sender, "_goto_selection_page", fake_goto)
    event = SimpleNamespace(
        unified_msg_origin="origin",
        get_sender_id=lambda: "user",
        get_button_interaction=lambda: SimpleNamespace(
            action_id="music_page_prev",
            data={"selection_id": "sel", "page": -1},
        ),
        stop_event=lambda: calls.append("stop"),
    )
    context = {
        "event": event,
        "songs": _songs(SELECT_PAGE_SIZE + 1),
        "player": None,
        "page": 0,
        "mode": "text",
        "message_id": "m",
        "handled": False,
        "expires_at": time.monotonic() + 60,
    }
    sender._selection_contexts = {"sel": context}
    sender._selection_active = {"origin:user": "sel"}

    await sender.handle_selection_button(event)
    assert calls == ["stop"]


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
