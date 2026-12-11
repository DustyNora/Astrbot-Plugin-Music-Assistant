from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from core.model import Song

from .source_checks import (
    check_audio,
    check_lyrics,
    find_song,
)

if TYPE_CHECKING:
    from core.platform import BaseMusicPlayer


pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.parametrize("music_player", ["netease"], indirect=True),
]

TITLE = "平凡之路"
ARTIST = "朴树"
SONG_ID = "28815250"


async def test_search(music_player: BaseMusicPlayer) -> None:
    """Verify the source returns the expected recording.

    Args:
        music_player: Configured music adapter.
    """
    await find_song(music_player, TITLE, ARTIST, song_id=SONG_ID)


async def test_download_audio(music_player: BaseMusicPlayer) -> None:
    """Verify that the source serves readable audio.

    Args:
        music_player: Configured music adapter.
    """
    song = Song(id=SONG_ID, source="netease")
    await check_audio(music_player, song)


async def test_lyrics(music_player: BaseMusicPlayer) -> None:
    """Verify that the source returns lyrics for the recording.

    Args:
        music_player: Configured music adapter.
    """
    song = Song(id=SONG_ID, source="netease")
    await check_lyrics(music_player, song)
