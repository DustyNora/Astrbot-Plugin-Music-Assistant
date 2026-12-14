from __future__ import annotations

import asyncio
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from core.model import Song
    from core.platform import BaseMusicPlayer

TIMEOUT = 30


async def find_song(
    player: BaseMusicPlayer,
    title: str,
    artist: str,
    *,
    song_id: str | None = None,
    sub_source: str | None = None,
    keyword: str | None = None,
) -> Song:
    """Search the live source and select the expected recording.

    Args:
        player: Configured music adapter.
        title: Expected song title.
        artist: Expected artist within the returned credits.
        song_id: Expected ID when the service has a known stable identifier.
        sub_source: Optional aggregator catalog to target explicitly.
        keyword: Optional catalog-specific query.

    Returns:
        The matching song with the source metadata required for playback.

    Raises:
        AssertionError: If the source returns no matching song.
        TimeoutError: If the search exceeds the request deadline.
    """
    async with asyncio.timeout(TIMEOUT):
        songs = await player.fetch_songs(
            keyword or f"{artist} {title}", limit=5, extra=sub_source
        )

    source = player.platform.name
    assert songs, f"{source} search returned no songs"
    for song in songs:
        if (
            song.id
            and (song_id is None or song.id == song_id)
            and (song.name or "").strip().casefold() == title.casefold()
            and artist.casefold() in (song.artists or "").casefold()
        ):
            return song

    candidates = [(song.name, song.artists, song.id) for song in songs]
    raise AssertionError(f"{source} search missed {artist} - {title}: {candidates!r}")


async def check_audio(player: BaseMusicPlayer, song: Song) -> float:
    """Download one recording through the adapter and read its audio duration.

    Args:
        player: Configured music adapter.
        song: Recording to resolve and download.

    Returns:
        The duration of the downloaded audio, in seconds.

    Raises:
        AssertionError: If playback metadata or readable audio is unavailable.
        TimeoutError: If resolution and download exceed the request deadline.
    """
    from mutagen import File

    source = player.platform.name
    async with asyncio.timeout(TIMEOUT):
        song = await player.fetch_extra(song)
        assert song.audio_url, f"{source} did not return a playback URL"
        path = await player.download_audio(song)

    assert path is not None and path.is_file(), f"{source} audio download failed"
    audio = File(path)
    assert audio is not None and audio.info.length > 0, f"Invalid {source} audio file"
    return audio.info.length


async def check_lyrics(player: BaseMusicPlayer, song: Song) -> None:
    """Verify that a recording has a timestamped line with lyrics.

    Args:
        player: Configured music adapter.
        song: Recording whose lyrics should be checked.

    Raises:
        AssertionError: If the source does not return timed lyrics.
        TimeoutError: If lyric resolution exceeds the request deadline.
    """
    async with asyncio.timeout(TIMEOUT):
        song = await player.fetch_lyrics(song)
        song = await player.resolve_lyrics(song)

    lyrics = song.lyrics or ""
    assert re.search(
        r"(?m)^\ufeff?[ \t]*(?:\[\d+:\d{2}(?:[.:]\d+)?\])+[ \t]*[^\s\[]", lyrics
    ), f"{player.platform.name} did not return timed lyrics"
