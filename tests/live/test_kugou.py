from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from .source_checks import (
    check_audio,
    check_lyrics,
    find_song,
)

if TYPE_CHECKING:
    from core.platform import BaseMusicPlayer


pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.parametrize("music_player", ["kugou"], indirect=True),
]

TITLE = "晴天"
ARTIST = "周杰伦"


async def test_search(music_player: BaseMusicPlayer) -> None:
    """Verify the source returns the expected recording.

    Args:
        music_player: Configured music adapter.
    """
    await find_song(music_player, TITLE, ARTIST)


async def test_download_audio(music_player: BaseMusicPlayer) -> None:
    """Verify that the source serves readable audio.

    Args:
        music_player: Configured music adapter.
    """
    if not (music_player.platform_cfg.cookies or "").strip():
        pytest.skip("Log in to KuGou Music to run this audio test.")
    song = await find_song(music_player, TITLE, ARTIST)
    await check_audio(music_player, song)


async def test_lyrics(music_player: BaseMusicPlayer) -> None:
    """Verify that the source returns lyrics for the recording.

    Args:
        music_player: Configured music adapter.
    """
    song = await find_song(music_player, TITLE, ARTIST)
    await check_lyrics(music_player, song)
