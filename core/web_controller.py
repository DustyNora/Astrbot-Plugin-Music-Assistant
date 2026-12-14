import asyncio
import base64
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from astrbot.api import logger
from astrbot.api.star import Context
from astrbot.api.web import error_response, json_response, request

from .audio_tools import find_ffmpeg, list_encoders
from .auto_probe import read_auto_state
from .config import PluginConfig
from .model import Song
from .music_service import MusicService
from .source_probe import SourceProbe
from .font_downloader import check_font, download_full_font
from .voice_env import check_pilk, install_pilk

QUALITY_LABELS: dict[str, str] = {
    "standard": "128kbps",
    "higher": "192kbps",
    "exhigh": "320kbps",
    "lossless": "FLAC",
    "hires": "Hi-Res",
    "surround": "杜比全景声",
    "master": "母带",
    "flac24bit": "24bit FLAC",
    "flac": "FLAC",
    "320k": "320kbps",
    "128k": "128kbps",
}


class WebController:
    """Register and handle music plugin view APIs."""

    def __init__(
        self,
        context: Context,
        cfg: PluginConfig,
        music_service: MusicService,
        reload_hook: Callable[[], None] | None = None,
    ):
        self.cfg = cfg
        self.music_service = music_service
        self.store = music_service.store
        self._started_at = time.time()
        self._reload_hook = reload_hook
        self._reload_lock = asyncio.Lock()
        self._version = ""
        self._lx_probe = SourceProbe(getattr(cfg, "data_dir", None))
        self._lx_probe_task: asyncio.Task | None = None
        self._login_states: dict[str, dict[str, str | None]] = {}
        self._login_locks = {
            "qqmusic": asyncio.Lock(),
            "kugou": asyncio.Lock(),
        }
        self._voice_install_lock = asyncio.Lock()
        routes = [            ("/sources", self.list_sources, ["GET"], "List enabled music sources"),
            ("/logins", self.list_logins, ["GET"], "List music login states"),
            (
                "/logins/<platform>",
                self.start_login,
                ["POST"],
                "Start a music QR login",
            ),
            ("/search", self.search, ["POST"], "Search music for the plugin view"),
            ("/play", self.play, ["POST"], "Resolve audio for the plugin view"),
            ("/lyrics", self.lyrics, ["POST"], "Fetch lyrics for the plugin view"),
            ("/favorites", self.list_favorites, ["GET"], "List favorite songs"),
            ("/favorites", self.set_favorite, ["POST"], "Set song favorite state"),
            ("/history", self.list_history, ["GET"], "List playback history"),
            ("/history", self.record_play, ["POST"], "Confirm browser playback"),
            ("/history/clear", self.clear_history, ["POST"], "Clear playback history"),
            ("/history/random", self.random_history, ["GET"], "Pick a history song"),
            (
                "/history/<song_id>/delete",
                self.delete_history,
                ["POST"],
                "Delete song history",
            ),
            ("/playlists", self.list_playlists, ["GET"], "List playlists"),
            ("/playlists", self.create_playlist, ["POST"], "Create a playlist"),
            (
                "/playlists/import",
                self.import_playlist,
                ["POST"],
                "Import a remote playlist",
            ),
            ("/playlists/<playlist_id>", self.get_playlist, ["GET"], "Get a playlist"),
            (
                "/playlists/<playlist_id>/rename",
                self.rename_playlist,
                ["POST"],
                "Rename a playlist",
            ),
            (
                "/playlists/<playlist_id>/delete",
                self.delete_playlist,
                ["POST"],
                "Delete a playlist",
            ),
            (
                "/playlists/<playlist_id>/songs",
                self.list_playlist_songs,
                ["GET"],
                "List playlist songs",
            ),
            (
                "/playlists/<playlist_id>/songs",
                self.add_playlist_song,
                ["POST"],
                "Collect a song",
            ),
            (
                "/playlists/<playlist_id>/songs/<song_id>/remove",
                self.remove_playlist_song,
                ["POST"],
                "Remove a playlist song",
            ),
            (
                "/playlists/<playlist_id>/order",
                self.reorder_playlist_songs,
                ["POST"],
                "Reorder playlist songs",
            ),
            (
                "/console/overview",
                self.console_overview,
                ["GET"],
                "Console dashboard data",
            ),
            (
                "/console/events",
                self.console_events,
                ["GET"],
                "List recent runtime events",
            ),
            (
                "/console/test",
                self.console_test,
                ["POST"],
                "Test one music source",
            ),
            (
                "/console/sources/reorder",
                self.console_sources_reorder,
                ["POST"],
                "Persist a new search order for platform sources",
            ),
            (
                "/console/sources/toggle",
                self.console_sources_toggle,
                ["POST"],
                "Enable or disable a platform source at runtime",
            ),
            (
                "/console/reload",
                self.console_reload,
                ["POST"],
                "Reload music sources",
            ),
            (
                "/console/vacuum",
                self.console_vacuum,
                ["POST"],
                "Compact the music database",
            ),
            (
                "/console/events/clear",
                self.console_clear_events,
                ["POST"],
                "Clear runtime events",
            ),
            (
                "/console/lx/import",
                self.console_lx_import,
                ["POST"],
                "Import a local LX source script",
            ),
            (
                "/console/lx/remove",
                self.console_lx_remove,
                ["POST"],
                "Remove an imported LX source",
            ),
            (
                "/console/lx/activate",
                self.console_lx_activate,
                ["POST"],
                "Switch the active LX source",
            ),
            (
                "/console/lx/builtin",
                self.console_lx_builtin,
                ["POST"],
                "Switch the bundled built-in LX source",
            ),
            (
                "/console/lx/probe",
                self.console_lx_probe,
                ["GET", "POST"],
                "Get or run LX source platform/quality availability probe",
            ),
            (
                "/console/voice/env",
                self.console_voice_env,
                ["GET"],
                "Check voice dependencies (ffmpeg, pilk) and format memory",
            ),
            (
                "/console/voice/install",
                self.console_voice_install,
                ["POST"],
                "Install a voice dependency (ffmpeg or pilk) on demand",
            ),
            (
                "/console/settings",
                self.console_settings,
                ["GET", "POST"],
                "Read or update editable plugin settings",
            ),
        ]
        for route, handler, methods, description in routes:
            async def _guarded(*args, _handler=handler, _route=route, **kwargs):
                """兜住所有未捕获异常：处理器崩溃必须返回 JSON，不能给空响应体。

                空响应会让前端 bridge 解析 JSON 时报
                “Unexpected end of JSON input”，用户看到的是无意义报错。
                """
                try:
                    return await _handler(*args, **kwargs)
                except Exception as exc:  # noqa: BLE001 - 统一出口
                    logger.exception(f"API {_route} failed: {exc}")
                    return error_response(f"接口异常（{_route}）：{exc}", status_code=500)

            context.register_web_api(
                f"/{self.cfg._plugin_name}{route}", _guarded, methods, description
            )

    @staticmethod
    def _positive_id(value: Any, name: str) -> int:
        """Validate IDs shared by resource paths and JSON references.

        Args:
            value: Integer or decimal string to validate.
            name: Field name included in validation errors.

        Returns:
            A positive SQLite integer ID.

        Raises:
            ValueError: If the value is not a valid positive ID.
        """
        if isinstance(value, bool) or not isinstance(value, (str, int)):
            raise ValueError(f"{name} must be a positive integer")
        try:
            number = int(value)
        except ValueError:
            raise ValueError(f"{name} must be a positive integer") from None
        if not 0 < number <= 2**63 - 1:
            raise ValueError(f"{name} must be a positive SQLite integer")
        return number

    @staticmethod
    def _pagination() -> tuple[int, int]:
        """Validate common list query parameters.

        Returns:
            A limit between 1 and 200 and a nonnegative offset.

        Raises:
            ValueError: If either query parameter is invalid.
        """
        try:
            limit = int(request.query.get("limit", "50"))
            offset = int(request.query.get("offset", "0"))
        except ValueError:
            raise ValueError("limit and offset must be integers") from None
        if not 1 <= limit <= 200 or not 0 <= offset <= 2**63 - 1:
            raise ValueError(
                "limit must be between 1 and 200; offset must be nonnegative"
            )
        return limit, offset

    def _serialize_song(self, player: str, song: Song) -> dict[str, Any]:
        """Expose replay metadata consistently across search, history, and playlists.

        Args:
            player: Adapter identifier used to replay the song.
            song: Song whose public metadata should be returned.

        Returns:
            JSON-compatible song data without local paths, lyrics, or comments.
            available indicates whether the adapter is currently enabled.
        """
        return {
            **{
                name: getattr(song, name)
                for name in (
                    "name",
                    "artists",
                    "duration",
                    "cover_url",
                    "page_url",
                    "audio_url",
                    "card_type",
                    "quality",
                    "note",
                    "album_id",
                    "album_audio_id",
                )
            },
            "id": str(song.id).strip(),
            "source": (song.source or player).strip().lower(),
            "player": player,
            "available": self.music_service.get_player(player) is not None,
        }

    async def _read_song(self, payload: Any) -> tuple[str, Song]:
        """Read a stored reference or validated song metadata from a request.

        Args:
            payload: Object containing stored_song_id or a song object. The play
                endpoint's existing song_id/platform form is also accepted.

        Returns:
            Adapter identifier and the selected song.

        Raises:
            ValueError: If the reference or metadata is invalid.
            LookupError: If a referenced stored song does not exist.
        """
        if not isinstance(payload, dict):
            raise ValueError("request body must be an object")
        if "stored_song_id" in payload:
            song_id = self._positive_id(payload["stored_song_id"], "stored_song_id")
            entry = await self.store.get_song(song_id)
            if entry is None:
                raise LookupError("stored song does not exist")
            return entry["player"], entry["song"]
        data = payload.get("song", payload)
        if not isinstance(data, dict):
            raise ValueError("song must be an object")
        song_id = data.get("id", data.get("song_id"))
        if isinstance(song_id, bool) or not isinstance(song_id, (str, int)):
            raise ValueError("song id must be a string or integer")
        song_id = str(song_id).strip()
        if not song_id or len(song_id) > 128:
            raise ValueError("song id must contain 1 to 128 characters")
        player = data.get("player", data.get("platform"))
        if not isinstance(player, str) or not player.strip() or len(player) > 64:
            raise ValueError("player must contain 1 to 64 characters")
        player = player.strip().lower()
        adapter = self.music_service.get_player(player)
        if adapter is not None:
            player = adapter.platform.name
        metadata = {}
        for name in (
            "source",
            "name",
            "artists",
            "cover_url",
            "page_url",
            "audio_url",
            "card_type",
            "quality",
            "note",
            "duration",
            "album_id",
            "album_audio_id",
        ):
            value = data.get(name)
            if value is None:
                continue
            if name in {"duration", "album_id", "album_audio_id"}:
                if type(value) is not int or not 0 <= value <= 2**63 - 1:
                    raise ValueError(f"{name} must be a nonnegative integer")
            elif not isinstance(value, str) or len(value) > 4096:
                raise ValueError(f"{name} must be a string of at most 4096 characters")
            metadata[name] = value
        metadata["source"] = (
            metadata.get("source") or player
        ).strip().lower() or player
        return player, Song(id=song_id, **metadata)

    async def _serialize_entries(
        self, entries: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Serialize a page with favorite state using one batch identity query.

        Args:
            entries: Store entries or search results containing player and Song.

        Returns:
            Public entries with is_favorite included in each nested song.
        """
        favorites = await self.store.favorite_keys()
        result = []
        for entry in entries:
            song = self._serialize_song(entry["player"], entry["song"])
            song["is_favorite"] = (
                song["player"],
                song["source"],
                song["id"],
            ) in favorites
            result.append(entry | {"song": song})
        return result

    async def list_favorites(self):
        """Return favorites independently from editable custom playlists."""
        try:
            limit, offset = self._pagination()
        except ValueError as exc:
            return error_response(str(exc))
        entries, total = await self.store.list_favorites(limit=limit, offset=offset)
        return json_response(
            {
                "items": await self._serialize_entries(entries),
                "total": total,
                "limit": limit,
                "offset": offset,
            }
        )

    async def set_favorite(self):
        """Set an explicit favorite state without recording a play."""
        payload = await request.json(default={})
        favorite = payload.get("favorite") if isinstance(payload, dict) else None
        if type(favorite) is not bool:
            return error_response("favorite must be a boolean")
        try:
            player, song = await self._read_song(payload)
            song_id = await self.store.set_favorite(player, song, favorite)
        except ValueError as exc:
            return error_response(str(exc))
        except LookupError as exc:
            return error_response(str(exc), status_code=404)
        return json_response({"song_id": song_id, "is_favorite": favorite})

    async def list_sources(self):
        """Return enabled sources in the same configured order as search fallback.

        Returns:
            Source identifiers and display names ordered by ascending priority.
        """
        return json_response(
            {
                "sources": [
                    {
                        "name": player.platform.name,
                        "display_name": player.platform.display_name,
                        "supports_playlist_import": player.supports_playlist_import,
                        "logged_in": player.is_logged_in(),
                    }
                    for player in self.music_service.get_players_by_priority()
                ]
            }
        )

    async def list_logins(self):
        """Return QR-login providers without exposing stored credentials.

        Returns:
            JSON response containing provider configuration and transient login
            state, including an active QR image when available.
        """
        providers = []
        configured_players = set(self.cfg.players.keys())
        for name, display_name in (
            ("qqmusic", "QQ Music"),
            ("kugou", "KuGou Music"),
        ):
            if name not in configured_players:
                continue
            player_config = getattr(self.cfg.players, name)
            cookies = player_config.cookies or ""
            configured = (
                bool(player_config.uin)
                and ("qqmusic_key=" in cookies or "qm_keyst=" in cookies)
                if name == "qqmusic"
                else "token=" in cookies and "userid=" in cookies
            )
            state = self._login_states.get(name, {})
            status = state.get("status") or "idle"
            providers.append(
                {
                    "name": name,
                    "display_name": display_name,
                    "configured": configured,
                    "status": status,
                    "qr_code": state.get("qr_code")
                    if status in {"starting", "waiting"}
                    else None,
                }
            )
        return json_response({"platforms": providers})

    async def start_login(self, platform: str):
        """Start one provider's existing QR login flow for the plugin view.

        Args:
            platform: Login provider identifier from the request path.

        Returns:
            JSON response containing the current transient login status.
        """
        platform = platform.strip().lower()
        if platform not in self._login_locks:
            return error_response("unsupported music login provider")
        if platform not in set(self.cfg.players.keys()):
            return error_response(
                "music login provider is not configured", status_code=404
            )

        async with self._login_locks[platform]:
            current = self._login_states.get(platform)
            if current and current.get("status") in {"starting", "waiting"}:
                return json_response({"status": current["status"]})

            state: dict[str, str | None] = {
                "status": "starting",
                "qr_code": None,
            }
            self._login_states[platform] = state

            async def on_qr(image: bytes) -> None:
                if not image:
                    state["status"] = "error"
                    return
                state["qr_code"] = "data:image/png;base64," + base64.b64encode(
                    image
                ).decode("ascii")
                state["status"] = "waiting"

            async def on_message(message: str) -> None:
                if "成功" in message:
                    state["status"] = "success"
                elif "过期" in message or "超时" in message:
                    state["status"] = "expired"
                elif "已有" in message:
                    state["status"] = "busy"
                elif "失败" in message or "无法" in message:
                    state["status"] = "error"
                else:
                    state["status"] = "waiting"
                if state["status"] not in {"starting", "waiting"}:
                    state["qr_code"] = None

            try:
                await self.music_service.start_login(platform, on_qr, on_message)
            except ValueError as exc:
                state["status"] = "error"
                return error_response(str(exc))
            except Exception as exc:
                state["status"] = "error"
                logger.warning(
                    f"Plugin music view could not start {platform} login: {exc}"
                )
                return error_response("failed to start music login", status_code=502)
            if state["status"] == "starting":
                state["status"] = "error"
            return json_response({"status": state["status"]})

    async def search(self):
        """Search enabled music sources using view input."""
        payload = await request.json(default={})
        query = payload.get("query") if isinstance(payload, dict) else None
        platform = payload.get("platform", "") if isinstance(payload, dict) else ""
        if not isinstance(query, str) or not query.strip() or len(query) > 200:
            return error_response("query must contain 1 to 200 characters")
        if not isinstance(platform, str):
            return error_response("platform must be a string")
        try:
            result = await self.music_service.search_songs(
                query.strip(),
                platform=platform.strip(),
                limit=100,
                fallback=not platform.strip(),
                require_match=False,
            )
        except ValueError as exc:
            return error_response(str(exc))
        return json_response(
            {
                "source": result.player.platform.display_name
                if result.player
                else None,
                "attempted_sources": result.attempted_sources,
                "songs": [
                    entry["song"]
                    for entry in await self._serialize_entries(
                        [
                            {
                                "player": result.player.platform.name
                                if result.player
                                else platform.strip(),
                                "song": song,
                            }
                            for song in result.songs
                        ]
                    )
                ],
            }
        )

    async def lyrics(self):
        """Find lyrics for a song using the selected source policy."""
        payload = await request.json(default={})
        query = payload.get("query") if isinstance(payload, dict) else None
        artist = payload.get("artist", "") if isinstance(payload, dict) else ""
        platform = payload.get("platform", "") if isinstance(payload, dict) else ""
        if not isinstance(query, str) or not query.strip() or len(query) > 200:
            return error_response("query must contain 1 to 200 characters")
        if not isinstance(artist, str) or not isinstance(platform, str):
            return error_response("artist and platform must be strings")
        try:
            result = await self.music_service.find_lyrics(
                query.strip(),
                artist=artist.strip(),
                platform=platform.strip(),
                fallback=not platform.strip(),
            )
        except ValueError as exc:
            return error_response(str(exc))
        if result.best_song is None or not result.best_song.lyrics:
            return json_response(
                {"lyrics": None, "attempted_sources": result.attempted_sources}
            )
        return json_response(
            {
                "lyrics": result.best_song.lyrics,
                "source": result.player.platform.display_name
                if result.player
                else None,
            }
        )

    async def play(self):
        """Resolve a selected song's audio URL for the music view.

        Returns:
            The resolved audio URL, source display name, and replay metadata.
            Resolving audio does not record history; the browser confirms playback
            through POST /history after its audio element starts playing.
        """
        payload = await request.json(default={})
        try:
            platform, song = await self._read_song(payload)
        except ValueError as exc:
            return error_response(str(exc))
        except LookupError as exc:
            return error_response(str(exc), status_code=404)
        player = self.music_service.get_player(platform)
        if player is None:
            return error_response("music source is unavailable", status_code=404)

        try:
            song = await self.music_service.resolve_song(player, song)
        except Exception as exc:
            logger.warning(
                f"Plugin music view failed to resolve audio from {platform}: {exc}"
            )
            return error_response("failed to resolve audio", status_code=502)
        if not song.audio_url:
            return error_response("audio is unavailable for this song", status_code=502)
        return json_response(
            {
                "audio_url": song.audio_url,
                "source": player.platform.display_name,
                "song": (
                    await self._serialize_entries(
                        [{"player": player.platform.name, "song": song}]
                    )
                )[0]["song"],
            }
        )

    async def list_history(self):
        """Return a paginated history catalog filtered by player and actual source."""
        try:
            limit, offset = self._pagination()
        except ValueError as exc:
            return error_response(str(exc))
        filters = {
            "player": request.query.get("player"),
            "source": request.query.get("source"),
        }
        entries = await self.store.list_history(limit=limit, offset=offset, **filters)  # type: ignore
        return json_response(
            {
                "items": await self._serialize_entries(entries),
                "total": await self.store.count_history(**filters),
                "limit": limit,
                "offset": offset,
            }
        )

    async def random_history(self):
        """Pick a history entry with the same optional source filters as the catalog."""
        entries = await self.store.list_history(
            limit=1,
            random_order=True,
            player=request.query.get("player"),
            source=request.query.get("source"),
        )
        entry = entries[0] if entries else None
        return json_response(
            {"item": (await self._serialize_entries([entry]))[0] if entry else None}
        )

    async def record_play(self):
        """Record one browser playback confirmation, never an audio-resolution request."""
        try:
            player, song = await self._read_song(await request.json(default={}))
            song_id = await self.store.record_play(player, song)
        except ValueError as exc:
            return error_response(str(exc))
        except LookupError as exc:
            return error_response(str(exc), status_code=404)
        return json_response({"song_id": song_id})

    async def delete_history(self, song_id: str):
        """Delete a history entry by its local song ID.

        Args:
            song_id: Local song ID from the resource path.

        Returns:
            A deletion acknowledgement, or a validation/not-found response.
        """
        try:
            entry = await self.store.get_song(self._positive_id(song_id, "song_id"))
        except ValueError as exc:
            return error_response(str(exc))
        if entry is None or not await self.store.delete_history(
            entry["player"], entry["song"].id, source=entry["song"].source
        ):
            return error_response("history entry does not exist", status_code=404)
        return json_response({"deleted": True})

    async def clear_history(self):
        """Clear all history while retaining songs and playlist memberships."""
        return json_response({"deleted": await self.store.clear_history()})

    async def list_playlists(self):
        """Return paginated playlists with song counts."""
        try:
            limit, offset = self._pagination()
        except ValueError as exc:
            return error_response(str(exc))
        return json_response(
            {
                "items": await self.store.list_playlists(limit=limit, offset=offset),
                "total": await self.store.count_playlists(),
                "limit": limit,
                "offset": offset,
            }
        )

    async def create_playlist(self):
        """Create an empty playlist using a nonempty name of at most 200 characters."""
        payload = await request.json(default={})
        name = payload.get("name") if isinstance(payload, dict) else None
        if not isinstance(name, str) or not name.strip() or len(name) > 200:
            return error_response("name must contain 1 to 200 characters")
        playlist_id = await self.store.create_playlist(name)
        return json_response(
            await self.store.get_playlist(playlist_id), status_code=201
        )

    async def import_playlist(self):
        """Fetch a remote playlist and save it atomically as a local playlist."""
        payload = await request.json(default={})
        reference = payload.get("reference") if isinstance(payload, dict) else None
        platform = payload.get("platform", "") if isinstance(payload, dict) else ""
        if (
            not isinstance(reference, str)
            or not reference.strip()
            or len(reference) > 2000
        ):
            return error_response("reference must contain 1 to 2000 characters")
        if not isinstance(platform, str) or len(platform) > 100:
            return error_response("platform must be a string of at most 100 characters")
        try:
            player, remote = await self.music_service.fetch_playlist(
                reference, platform=platform, limit=1000
            )
            name = remote.name.strip()[:200] or f"Imported playlist {remote.id}"
            playlist_id, imported, duplicates = await self.store.import_playlist(
                name, player.platform.name, remote.songs
            )
            playlist = await self.store.get_playlist(playlist_id)
        except (ValueError, NotImplementedError) as exc:
            return error_response(str(exc))
        except RuntimeError as exc:
            return error_response(str(exc), status_code=502)
        return json_response(
            {
                "playlist": playlist,
                "source": player.platform.name,
                "source_playlist_id": remote.id,
                "imported": imported,
                "duplicates": duplicates,
            },
            status_code=201,
        )

    async def get_playlist(self, playlist_id: str):
        """Return metadata and size for one playlist.

        Args:
            playlist_id: Local playlist ID from the resource path.

        Returns:
            Playlist metadata, or a validation/not-found response.
        """
        try:
            playlist = await self.store.get_playlist(
                self._positive_id(playlist_id, "playlist_id")
            )
        except ValueError as exc:
            return error_response(str(exc))
        if playlist is None:
            return error_response("playlist does not exist", status_code=404)
        return json_response(playlist)

    async def rename_playlist(self, playlist_id: str):
        """Rename a playlist without changing membership.

        Args:
            playlist_id: Local playlist ID from the resource path.

        Returns:
            An update acknowledgement, or a validation/not-found response.
        """
        payload = await request.json(default={})
        name = payload.get("name") if isinstance(payload, dict) else None
        if not isinstance(name, str) or not name.strip() or len(name) > 200:
            return error_response("name must contain 1 to 200 characters")
        try:
            updated = await self.store.rename_playlist(
                self._positive_id(playlist_id, "playlist_id"), name
            )
        except ValueError as exc:
            return error_response(str(exc))
        if not updated:
            return error_response("playlist does not exist", status_code=404)
        return json_response({"updated": True})

    async def delete_playlist(self, playlist_id: str):
        """Delete a playlist without deleting shared songs or history.

        Args:
            playlist_id: Local playlist ID from the resource path.

        Returns:
            A deletion acknowledgement, or a validation/not-found response.
        """
        try:
            deleted = await self.store.delete_playlist(
                self._positive_id(playlist_id, "playlist_id")
            )
        except ValueError as exc:
            return error_response(str(exc))
        if not deleted:
            return error_response("playlist does not exist", status_code=404)
        return json_response({"deleted": True})

    async def list_playlist_songs(self, playlist_id: str):
        """Return a playlist page in saved playback order.

        Args:
            playlist_id: Local playlist ID from the resource path.

        Returns:
            Entries with local song IDs, song metadata, positions, and added times.
        """
        try:
            playlist_id_int = self._positive_id(playlist_id, "playlist_id")
            limit, offset = self._pagination()
            entries = await self.store.list_playlist_songs(
                playlist_id_int, limit=limit, offset=offset
            )
        except ValueError as exc:
            return error_response(str(exc))
        except LookupError as exc:
            return error_response(str(exc), status_code=404)
        playlist = await self.store.get_playlist(playlist_id_int)
        if playlist is None:
            return error_response("playlist does not exist", status_code=404)
        return json_response(
            {
                "items": await self._serialize_entries(entries),
                "total": playlist["song_count"],
                "limit": limit,
                "offset": offset,
            }
        )

    async def add_playlist_song(self, playlist_id: str):
        """Collect a search result or stored song without recording playback.

        Args:
            playlist_id: Local playlist ID from the resource path.

        Returns:
            Whether a new membership was added; duplicates update metadata only.
        """
        try:
            playlist_id_int = self._positive_id(playlist_id, "playlist_id")
            player, song = await self._read_song(await request.json(default={}))
            added = await self.store.add_playlist_song(playlist_id_int, player, song)
        except ValueError as exc:
            return error_response(str(exc))
        except LookupError as exc:
            return error_response(str(exc), status_code=404)
        return json_response({"added": added})

    async def remove_playlist_song(self, playlist_id: str, song_id: str):
        """Remove one membership without affecting other references.

        Args:
            playlist_id: Local playlist ID from the resource path.
            song_id: Local song ID from the resource path.

        Returns:
            A deletion acknowledgement, or a validation/not-found response.
        """
        try:
            deleted = await self.store.remove_playlist_song(
                self._positive_id(playlist_id, "playlist_id"),
                self._positive_id(song_id, "song_id"),
            )
        except ValueError as exc:
            return error_response(str(exc))
        if not deleted:
            return error_response("playlist song does not exist", status_code=404)
        return json_response({"deleted": True})

    async def reorder_playlist_songs(self, playlist_id: str):
        """Replace the complete playlist order, rejecting stale or invalid membership.

        Args:
            playlist_id: Local playlist ID from the resource path.

        Returns:
            An update acknowledgement, or a validation/not-found response.
        """
        payload = await request.json(default={})
        song_ids = payload.get("song_ids") if isinstance(payload, dict) else None
        if not isinstance(song_ids, list):
            return error_response("song_ids must be an array of local song IDs")
        try:
            playlist_id_int = self._positive_id(playlist_id, "playlist_id")
            ids = [self._positive_id(value, "song_ids item") for value in song_ids]
            await self.store.reorder_playlist_songs(playlist_id_int, ids)
        except ValueError as exc:
            return error_response(str(exc))
        except LookupError as exc:
            return error_response(str(exc), status_code=404)
        return json_response({"updated": True})

    def _plugin_version(self) -> str:
        """Read the plugin version from metadata once per process."""
        if self._version:
            return self._version
        version = ""
        path = Path(__file__).resolve().parents[1] / "metadata.yaml"
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.startswith("version:"):
                    version = line.split(":", 1)[1].strip()
                    break
        except OSError:
            version = ""
        self._version = version or "unknown"
        return self._version

    @staticmethod
    def _dir_bytes(path: Path) -> int:
        """Sum file sizes under one directory, ignoring unreadable entries."""
        total = 0
        try:
            for entry in path.rglob("*"):
                try:
                    if entry.is_file():
                        total += entry.stat().st_size
                except OSError:
                    continue
        except OSError:
            return total
        return total

    async def console_overview(self):
        """Return runtime state, storage usage, and recent traffic for the console.

        Returns:
            JSON response with system info, storage counts, seven-day activity,
            source capabilities, request counters, and the active configuration
            summary. Nothing here changes plugin state.
        """
        stats = await self.store.stats()
        activity = await self.store.play_activity(days=7)
        usage = await self.store.source_usage()
        # 返回全部已配置平台（含停用的），前端据此渲染启停开关
        raw_sources = []
        for name in self.cfg.players.keys():
            config = getattr(self.cfg.players, name)
            player = self.music_service.get_player(name)
            cls = self.music_service.player_class(name)
            platform = getattr(cls, "platform", None) if cls else None
            if player is not None:
                raw_sources.append(
                    {
                        "name": player.platform.name,
                        "display_name": player.platform.display_name,
                        "enabled": True,
                        "priority": config.priority,
                        "logged_in": player.is_logged_in(),
                        "supports_playlist_import": player.supports_playlist_import,
                        "quality": getattr(config, "quality", None),
                        "trigger_words": list(getattr(config, "trigger_words", None) or []),
                        "qualities": [
                            {"value": value, "label": QUALITY_LABELS.get(value, value)}
                            for value in player.supported_audio_qualities
                        ],
                    }
                )
            elif platform is not None:
                raw_sources.append(
                    {
                        "name": name,
                        "display_name": platform.display_name,
                        "enabled": False,
                        "priority": config.priority,
                        "logged_in": False,
                        "supports_playlist_import": cls.supports_playlist_import,
                        "quality": getattr(config, "quality", None),
                        "trigger_words": list(getattr(config, "trigger_words", None) or []),
                        "qualities": [
                            {"value": value, "label": QUALITY_LABELS.get(value, value)}
                            for value in cls.supported_audio_qualities
                        ],
                    }
                )
        sources = sorted(raw_sources, key=lambda item: item["priority"])
        db_bytes = self._db_bytes()
        data_bytes = await asyncio.to_thread(self._dir_bytes, self.cfg.data_dir)
        lx_info: dict[str, Any] = {}
        lx_player = self._lx_player()
        describe = getattr(lx_player, "describe_source", None)
        if callable(describe):
            try:
                lx_info = describe()
            except Exception as exc:
                logger.warning(f"LX source description failed: {exc}")
        probe = self._lx_probe.cached()
        if probe is not None:
            lx_info["probe"] = probe
        if self._lx_probe_task is not None and not self._lx_probe_task.done():
            lx_info["probing"] = True
        return json_response(
            {
                "system": {
                    "version": self._plugin_version(),
                    "uptime": max(0, int(time.time() - self._started_at)),
                    "started_at": self._started_at,
                    "python": sys.version.split()[0],
                    "ffmpeg": find_ffmpeg(self.cfg.send_config.ffmpeg_path) or "",
                    "font": self.cfg.font_path.is_file(),
                    "data_dir": str(self.cfg.data_dir),
                },
                "storage": {
                    **stats,
                    "db_bytes": db_bytes,
                    "data_bytes": data_bytes,
                },
                "activity": activity,
                "usage": usage,
                "sources": sources,
                "lx": lx_info,
                "telemetry": self.music_service.telemetry.summary(),
                "config": {
                    "send_modes": list(self.cfg.send_config.send_modes),
                    "select_modes": list(self.cfg.search_config.select_modes),
                    "prefixes": [
                        {"prefix": prefix, "sub_source": sub_source or ""}
                        for prefix, sub_source in self.cfg.song_prefix_routes()
                    ],
                    "logins": sorted(self.cfg.players.keys()),
                },
            }
        )

    def _db_bytes(self) -> int:
        """Return the current database file size in bytes."""
        try:
            return self.cfg.db_path.stat().st_size
        except OSError:
            return 0

    async def console_events(self):
        """Return recent runtime events, newest first.

        Returns:
            A list of events filtered by optional kind and outcome. The ring is
            bounded, so older entries are dropped rather than paged.
        """
        kind = request.query.get("kind", "").strip().lower()
        if len(kind) > 24:
            return error_response("kind is too long")
        ok = {"true": True, "false": False}.get(
            request.query.get("ok", "").strip().lower()
        )
        try:
            limit = int(request.query.get("limit", "100"))
        except ValueError:
            return error_response("limit must be an integer")
        return json_response(
            {
                "events": self.music_service.telemetry.events(
                    limit=max(1, min(limit, 400)), kind=kind, ok=ok
                )
            }
        )

    async def console_test(self):
        """Search one source with a short query and report timing.

        Returns:
            Whether the source answered, the latency in milliseconds, and up to
            five candidate songs. Failures are reported in the payload instead
            of raising, so the console can show the source error verbatim.
        """
        payload = await request.json(default={})
        platform = payload.get("platform") if isinstance(payload, dict) else None
        query = payload.get("query") if isinstance(payload, dict) else None
        if not isinstance(platform, str) or not platform.strip():
            return error_response("platform is required")
        if not isinstance(query, str) or not query.strip() or len(query) > 200:
            return error_response("query must contain 1 to 200 characters")
        player = self.music_service.get_player(platform)
        if player is None:
            return error_response("music source is unavailable", status_code=404)
        started = time.perf_counter()
        try:
            result = await self.music_service.search_songs(
                query.strip(),
                platform=player.platform.name,
                limit=5,
                fallback=False,
                require_match=False,
            )
        except Exception as exc:
            logger.warning(f"Console source test failed for {platform}: {exc}")
            return json_response(
                {
                    "ok": False,
                    "ms": round((time.perf_counter() - started) * 1000),
                    "error": str(exc) or "request failed",
                    "songs": [],
                }
            )
        songs = await self._serialize_entries(
            [{"player": player.platform.name, "song": song} for song in result.songs]
        )
        return json_response(
            {
                "ok": bool(songs),
                "ms": round((time.perf_counter() - started) * 1000),
                "source": player.platform.display_name,
                "songs": [entry["song"] for entry in songs],
            }
        )

    async def console_reload(self):
        """Close and rebuild every enabled source, then rebind song prefixes.

        Returns:
            The reloaded source list, or an error response when rebuilding failed.
        """
        async with self._reload_lock:
            await self.music_service.close()
            try:
                await self.music_service.initialize()
                if self._reload_hook is not None:
                    self._reload_hook()
            except Exception as exc:
                logger.exception("Console source reload failed")
                return error_response(f"音源重载失败：{exc}", status_code=500)
        players = self.music_service.get_players_by_priority()
        return json_response(
            {
                "count": len(players),
                "sources": [player.platform.display_name for player in players],
            }
        )

    async def console_sources_reorder(self):
        """Persist the drag-and-drop search order of platform sources."""
        payload = await request.json(default={})
        order = payload.get("order") if isinstance(payload, dict) else None
        if not isinstance(order, list) or not all(isinstance(item, str) for item in order):
            return error_response("order must be a list of source names")
        try:
            await asyncio.to_thread(self.music_service.reorder_players, order)
        except ValueError as exc:
            return error_response(str(exc))
        return json_response({"ok": True})

    async def console_sources_toggle(self):
        """Enable or disable one platform source at runtime."""
        payload = await request.json(default={})
        name = payload.get("name") if isinstance(payload, dict) else None
        enable = payload.get("enable") if isinstance(payload, dict) else None
        if not isinstance(name, str) or not isinstance(enable, bool):
            return error_response("name (string) and enable (bool) are required")
        try:
            await self.music_service.set_player_enabled(name.strip(), enable)
        except ValueError as exc:
            return error_response(str(exc))
        return json_response({"ok": True})

    async def console_vacuum(self):
        """Compact the SQLite database and report reclaimed bytes."""
        try:
            freed = await self.store.vacuum()
        except Exception as exc:
            logger.exception("Database vacuum failed")
            return error_response(f"数据库整理失败：{exc}", status_code=500)
        return json_response({"freed": freed, "db_bytes": self._db_bytes()})

    async def console_clear_events(self):
        """Drop the in-memory request ring shown in the console."""
        self.music_service.telemetry.clear()
        return json_response({"cleared": True})

    @property
    def lx_probe(self) -> SourceProbe:
        """音源探测实例：WebUI 手动检测与每日自动检测共用同一份缓存。"""
        return self._lx_probe

    def _lx_player(self):
        """Return the LX player when it is loaded in this runtime."""
        lookup = getattr(self.music_service, "get_player", None)
        if not callable(lookup):
            return None
        try:
            return lookup("lx")
        except Exception:
            return None

    async def console_lx_import(self):
        """Store a local LX script, parse its endpoint, and select it.

        Returns:
            The refreshed LX source description. Scripts without a recognisable
            service endpoint are rejected with the parser message verbatim.
        """
        player = self._lx_player()
        importer = getattr(player, "import_source", None)
        if not callable(importer):
            return error_response("内置音源不可用", status_code=404)

        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("invalid payload")
        script = payload.get("script")
        name = payload.get("name")
        if not isinstance(script, str) or not script.strip():
            return error_response("script is required")
        if len(script.encode("utf-8")) > 2 * 1024 * 1024:
            return error_response("脚本超过 2 MB，无法导入")
        if name is not None and not isinstance(name, str):
            return error_response("name must be a string")

        try:
            await asyncio.to_thread(importer, (name or "").strip()[:40], script)
        except ValueError as exc:
            return error_response(str(exc))
        except Exception:
            logger.exception("LX source import failed")
            return error_response("音源导入失败", status_code=500)
        return json_response({"ok": True, "lx": player.describe_source()})

    async def console_lx_remove(self):
        """Delete one imported LX script and clear it when it was active."""
        player = self._lx_player()
        remover = getattr(player, "remove_source", None)
        if not callable(remover):
            return error_response("内置音源不可用", status_code=404)

        payload = await request.json(default={})
        item_id = payload.get("id") if isinstance(payload, dict) else None
        if not isinstance(item_id, str) or not item_id.strip():
            return error_response("id is required")
        removed = await asyncio.to_thread(remover, item_id.strip())
        if not removed:
            return error_response("本地音源不存在", status_code=404)
        return json_response({"ok": True, "lx": player.describe_source()})

    async def console_lx_activate(self):
        """Switch the active LX source, including back to the configured one."""
        player = self._lx_player()
        activate = getattr(player, "activate_source", None)
        if not callable(activate):
            return error_response("内置音源不可用", status_code=404)

        payload = await request.json(default={})
        item_id = payload.get("id") if isinstance(payload, dict) else None
        if not isinstance(item_id, str):
            return error_response("id must be a string")
        try:
            await asyncio.to_thread(activate, item_id.strip())
        except ValueError as exc:
            return error_response(str(exc))
        return json_response({"ok": True, "lx": player.describe_source()})

    async def console_lx_builtin(self):
        """Switch the bundled built-in LX source and persist the choice."""
        player = self._lx_player()
        activate = getattr(player, "activate_builtin", None)
        if not callable(activate):
            return error_response("内置音源不可用", status_code=404)

        payload = await request.json(default={})
        source_id = payload.get("id") if isinstance(payload, dict) else None
        if not isinstance(source_id, str):
            return error_response("id must be a string")
        try:
            await asyncio.to_thread(activate, source_id.strip())
        except ValueError as exc:
            return error_response(str(exc))
        try:
            await asyncio.to_thread(self.cfg.save_config)
        except Exception as exc:
            logger.warning(f"Failed to persist built-in source switch: {exc}")
        if self._reload_hook is not None:
            try:
                self._reload_hook()
            except Exception as exc:
                logger.warning(f"Failed to reload routes after built-in switch: {exc}")
        return json_response({"ok": True, "lx": player.describe_source()})

    async def console_lx_probe(self):
        """Return the cached LX availability matrix, or start a new probe.

        POST body 支持 ``source_id``：留空探测当前生效音源；指定某个内置音源
        id 只探测它；``"auto"`` 遍历全部内置音源并按平台汇总最优音源。
        """
        lx_player = self._lx_player()
        if lx_player is None:
            return error_response("内置音源不可用", status_code=404)

        if request.method == "GET":
            probe = self._lx_probe.cached()
            running = self._lx_probe_task is not None and not self._lx_probe_task.done()
            return json_response(
                {
                    "probing": running,
                    "result": probe,
                    "auto": read_auto_state(getattr(self.cfg, "data_dir", None)),
                    "lx": getattr(lx_player, "describe_source", lambda: {})(),
                }
            )

        task = self._lx_probe_task
        if task is not None and not task.done():
            return json_response({"ok": True, "probing": True})

        player = lx_player
        payload = await request.json(default={})
        source_id = (
            payload.get("source_id") if isinstance(payload, dict) else None
        )
        if source_id is not None and not isinstance(source_id, str):
            return error_response("source_id must be a string")

        async def _run():
            try:
                await self._lx_probe.run(player, source_id=source_id)
            except Exception as exc:
                logger.warning(f"LX probe failed: {exc}")

        self._lx_probe_task = asyncio.create_task(_run())
        return json_response({"ok": True, "probing": True})

    async def console_voice_env(self):
        """Report voice-send dependency status: ffmpeg, pilk, transcode config.

        The WebUI uses this to render the ``voice environment`` card and its
        one-click install buttons.
        """
        ffmpeg_path = find_ffmpeg(self.cfg.send_config.ffmpeg_path) or ""
        encoders = await list_encoders(ffmpeg_path or None)
        return json_response(
            {
                "pilk": check_pilk(),
                "font": check_font(self.cfg.font_path),
                "ffmpeg": {
                    "found": bool(ffmpeg_path),
                    "path": ffmpeg_path,
                    "amr": "libopencore_amrnb" in encoders,
                    "mp3": "libmp3lame" in encoders,
                },
                "voice_transcode": bool(
                    getattr(self.cfg.send_config, "voice_transcode", True)
                ),
            }
        )

    async def console_voice_install(self):
        """Install one voice dependency on demand.

        Body: ``{"target": "pilk" | "ffmpeg" | "font", "force": bool}``. Installs are
        serialized so double-clicks cannot start two downloads.
        """
        payload = await request.json(default={})
        target = payload.get("target") if isinstance(payload, dict) else None
        force = bool(payload.get("force")) if isinstance(payload, dict) else False
        if target not in ("pilk", "ffmpeg", "font"):
            return error_response("target must be 'pilk', 'ffmpeg' or 'font'")

        async with self._voice_install_lock:
            if target == "pilk":
                result = await install_pilk()
                return json_response({"ok": result["ok"], "message": result["message"], "target": target})

            if target == "font":
                current = check_font(self.cfg.font_path)
                if current["ok"] and current["full"]:
                    return json_response(
                        {"ok": True, "message": "当前已是完整字库，无需下载", "target": target}
                    )
                result = await download_full_font(self.cfg.font_path)
                return json_response({"ok": result["ok"], "message": result["message"], "target": target})

            from .ffmpeg_installer import install_ffmpeg

            outcome = await install_ffmpeg(self.cfg.data_dir, force=force)
            return json_response(
                {
                    "ok": outcome.ok,
                    "message": outcome.describe() if outcome.ok else outcome.message,
                    "target": target,
                }
            )

    async def console_settings(self):
        """Read or update the editable plugin settings from the WebUI.

        GET 返回白名单内的配置项定义与当前值；POST 按同一份白名单校验后写回
        配置并持久化。发送/搜索配置在每次点歌时现读，保存后无需重载即可生效。
        """
        if request.method == "GET":
            sections = []
            for spec in SETTINGS_SECTIONS:
                node = getattr(self.cfg, spec["key"], None)
                items = []
                for item in spec["items"]:
                    raw = getattr(node, item["key"], None)
                    items.append({**item, "value": _setting_out(item, raw)})
                sections.append({"key": spec["key"], "title": spec["title"], "items": items})
            return json_response({"sections": sections})

        payload = await request.json(default={})
        values = payload.get("values") if isinstance(payload, dict) else None
        if not isinstance(values, dict):
            return error_response("values is required")

        applied: dict[str, dict[str, Any]] = {}
        for section_key, section_values in values.items():
            spec = next(
                (item for item in SETTINGS_SECTIONS if item["key"] == section_key), None
            )
            if spec is None:
                return error_response(f"unknown settings section: {section_key}")
            if not isinstance(section_values, dict):
                return error_response(f"section {section_key} must be an object")
            node = getattr(self.cfg, section_key, None)
            if node is None:
                return error_response(f"settings section unavailable: {section_key}")
            for item_key, raw_value in section_values.items():
                item = next((x for x in spec["items"] if x["key"] == item_key), None)
                if item is None:
                    return error_response(f"unknown setting: {section_key}.{item_key}")
                try:
                    value = _setting_in(item, raw_value)
                except ValueError as exc:
                    return error_response(str(exc))
                setattr(node, item_key, value)
                applied.setdefault(section_key, {})[item_key] = value

        if applied:
            try:
                await asyncio.to_thread(self.cfg.save_config)
            except Exception as exc:
                logger.warning(f"Failed to persist settings: {exc}")
                return error_response(f"保存失败：{exc}", status_code=500)
        return json_response({"ok": True, "values": applied})


# ---------------------------------------------------------------------------
# WebUI 可编辑配置的白名单定义。type: bool / int / select / multi
# ---------------------------------------------------------------------------
SETTINGS_SECTIONS: list[dict[str, Any]] = [
    {
        "key": "send_config",
        "title": "发送与语音",
        "items": [
            {
                "key": "send_modes",
                "type": "multi",
                "ordered": True,
                "options": [
                    "ark_card",
                    "native_card",
                    "record_local",
                    "record_link",
                    "file_local",
                    "file_link",
                    "text",
                ],
                "label": "发送方式",
                "hint": "按序号顺序尝试，可用箭头调整优先级；语音/文件模式才需要转码",
            },
            {"key": "enable_comments", "type": "bool", "label": "附带热评"},
            {"key": "enable_lyrics", "type": "bool", "label": "附带歌词图"},
            {
                "key": "voice_format",
                "type": "select",
                "options": ["auto", "mp3", "amr", "off"],
                "label": "语音条格式",
                "hint": "off 表示不发语音条（不转码）",
            },
            {"key": "voice_transcode", "type": "bool", "label": "语音条转码"},
            {
                "key": "voice_payload",
                "type": "select",
                "options": ["auto", "file", "base64"],
                "label": "语音条上传方式",
            },
            {
                "key": "voice_max_seconds",
                "type": "int",
                "min": 0,
                "max": 3600,
                "label": "语音条最长时长（秒）",
                "hint": "0 = 不裁剪",
            },
            {"key": "onebot_direct_audio", "type": "bool", "label": "OneBot 音频直发"},
            {"key": "ffmpeg_auto_install", "type": "bool", "label": "ffmpeg 缺失时自动安装"},
            {"key": "return_play_song_result", "type": "bool", "label": "返回点歌结果给 LLM"},
        ],
    },
    {
        "key": "search_config",
        "title": "搜索与选歌",
        "items": [
            {"key": "song_limit", "type": "int", "min": 1, "max": 20, "label": "候选数量"},
            {
                "key": "select_modes",
                "type": "multi",
                "options": ["button", "text", "image", "single"],
                "label": "选歌方式",
            },
            {"key": "cards_per_row", "type": "int", "min": 1, "max": 5, "label": "候选图每行列数"},
            {"key": "timeout", "type": "int", "min": 5, "max": 300, "label": "选歌等待（秒）"},
            {"key": "recall_select", "type": "bool", "label": "成功后撤回候选"},
        ],
    },
    {
        "key": "lx_settings",
        "title": "换源与检测",
        "items": [
            {
                "key": "platform_order",
                "type": "text",
                "max_length": 200,
                "label": "跨平台顺序",
                "hint": "逗号分隔：wy,tx,kg,kw,qs,mg；留空用默认顺序",
                "placeholder": "wy,tx,kg,kw,qs,mg",
            },
            {
                "key": "script_order",
                "type": "text",
                "max_length": 200,
                "label": "跨脚本顺序",
                "hint": "按顺序尝试的已启用内置脚本 ID，逗号分隔；填 all 表示全部内置脚本，留空不跨脚本",
                "placeholder": "huibi,molan,hyw_1_3_1",
            },
            {
                "key": "platform_sources",
                "type": "text",
                "max_length": 200,
                "label": "各平台指定音源",
                "hint": "格式 平台=脚本，逗号分隔，如 wy=huibi,tx=molan",
                "placeholder": "wy=huibi,tx=molan",
            },
            {
                "key": "fallback_strategy",
                "type": "select",
                "options": ["quality_first", "script_first"],
                "label": "跨脚本与降级顺序",
                "hint": "同脚本先降级＝音质降到底再换脚本；跨脚本保高音质＝先试遍各脚本再降一档",
            },
            {
                "key": "auto_probe",
                "type": "bool",
                "label": "每天自动检测音源",
                "hint": "后台低占用并发探测全部内置音源，按解析覆盖挑最优",
            },
            {
                "key": "auto_probe_hour",
                "type": "int",
                "min": 0,
                "max": 23,
                "label": "自动检测时间（点）",
                "hint": "本地时间 0-23，建议低峰时段",
            },
            {
                "key": "auto_probe_apply",
                "type": "bool",
                "label": "自动切换到最优音源",
                "hint": "关闭时只记录检测结果，不改动当前内置音源",
            },
        ],
    },
]


def _setting_out(item: dict[str, Any], raw: Any) -> Any:
    """把配置里的原始值整理成前端可渲染的形态。"""
    if item["type"] == "multi":
        return [v for v in (raw or []) if v in item["options"]]
    if item["type"] == "int":
        try:
            return max(int(item.get("min", 0)), min(int(raw or 0), int(item.get("max", 0))))
        except (TypeError, ValueError):
            return item.get("min", 0)
    if item["type"] == "bool":
        return bool(raw)
    if item["type"] == "text":
        return str(raw or "")
    return raw if raw in item.get("options", [raw]) else (item.get("options") or [""])[0]


def _setting_in(item: dict[str, Any], raw: Any):
    """校验并转换前端提交的值；非法时抛 ``ValueError``。"""
    kind = item["type"]
    if kind == "bool":
        if not isinstance(raw, bool):
            raise ValueError(f"{item['label']} 需要布尔值")
        return raw
    if kind == "int":
        if isinstance(raw, bool) or not isinstance(raw, int):
            raise ValueError(f"{item['label']} 需要整数")
        return max(int(item.get("min", 0)), min(raw, int(item.get("max", 0))))
    if kind == "select":
        if raw not in item["options"]:
            raise ValueError(f"{item['label']} 仅支持 {'/'.join(item['options'])}")
        return raw
    if kind == "multi":
        if not isinstance(raw, list) or not raw:
            raise ValueError(f"{item['label']} 至少选择一项")
        picked: list[str] = []
        for value in raw:
            if value not in item["options"]:
                raise ValueError(f"{item['label']} 含无效选项：{value}")
            if value not in picked:
                picked.append(value)
        return picked
    if kind == "text":
        if not isinstance(raw, str):
            raise ValueError(f"{item['label']} 需要文本")
        limit = int(item.get("max_length", 500))
        return raw.strip()[:limit]
    raise ValueError(f"{item['label']} 类型不支持")
