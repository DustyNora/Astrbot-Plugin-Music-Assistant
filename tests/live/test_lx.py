from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from .source_checks import find_song

if TYPE_CHECKING:
    from core.platform import BaseMusicPlayer


pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.parametrize("music_player", ["lx"], indirect=True),
]

TITLE = "Rolling in the Deep"
ARTIST = "Adele"


async def test_search(music_player: BaseMusicPlayer) -> None:
    """Verify LX search delegates to a working sub-source.

    Args:
        music_player: Configured LX adapter.
    """
    song = await find_song(music_player, TITLE, ARTIST)
    assert song.source_params, "LX song is missing platform identifiers"
    assert song.source_params.get("platform") in {
        "wy",
        "tx",
        "kg",
        "kw",
        "qs",
        "mg",
    }
