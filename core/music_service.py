import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, fields
from urllib.parse import urlparse

from astrbot.api import logger

from .config import PluginConfig
from .model import Playlist, Song
from .music_store import MusicStore
from .platform import BaseMusicPlayer, BilibiliMusic, KuGouMusic, KuwoMusic, NetEaseMusic, QQMusic
from .platform.bilibili_login import BilibiliLogin
from .platform.kugou.kugou_login import KuGouLogin
from .platform.kuwo_login import KuwoLogin
from .platform.netease_login import NetEaseLogin
from .platform.qqmusic.qqmusic_login import QQMusicLogin
from .telemetry import Telemetry


@dataclass(slots=True)
class SearchResult:
    """Music search outcome shared by command, tool, and web entry points.

    Attributes:
        player: Source that provided the accepted results, if any.
        songs: Candidates from the accepted source, in their original order.
        best_song: The song selected by the matching policy, if any.
        attempted_sources: Display names of sources searched in attempt order.
    """

    player: BaseMusicPlayer | None = None
    songs: list[Song] = field(default_factory=list)
    best_song: Song | None = None
    attempted_sources: list[str] = field(default_factory=list)


class MusicService:
    """Own music sources and coordinate searches without message events."""

    def __init__(self, config: PluginConfig):
        """Create the service without opening source resources.

        Args:
            config: Plugin configuration shared with the source adapters.
        """
        self.cfg = config
        self.store = MusicStore(config.db_path)
        self.telemetry = Telemetry()
        self.players: list[BaseMusicPlayer] = []
        self._login_providers = {
            NetEaseMusic.platform.name: (
                NetEaseMusic.platform.display_name,
                NetEaseLogin(config),
            ),
            QQMusic.platform.name: (
                QQMusic.platform.display_name,
                QQMusicLogin(config),
            ),
            KuGouMusic.platform.name: (
                KuGouMusic.platform.display_name,
                KuGouLogin(config),
            ),
            KuwoMusic.platform.name: (
                KuwoMusic.platform.display_name,
                KuwoLogin(config),
            ),
            BilibiliMusic.platform.name: (
                BilibiliMusic.platform.display_name,
                BilibiliLogin(config),
            ),
        }

    def login_provider_list(self) -> list[tuple[str, str]]:
        """Return ``(platform, display_name)`` for every QR login provider."""
        return [
            (name, display_name)
            for name, (display_name, _) in self._login_providers.items()
        ]

    def login_provider_names(self) -> list[str]:
        """Return platform identifiers that support QR login."""
        return list(self._login_providers)

    def login_provider_configured(self, name: str) -> bool:
        """Whether a login provider already stores usable credentials."""
        provider = self._login_providers.get(name)
        if not provider:
            return False
        checker = getattr(provider[1], "is_configured", None)
        return bool(checker()) if callable(checker) else False

    def refresh_credentials(self) -> None:
        """Reload cached platform credentials after a QR login succeeds."""
        for player in self.players:
            refresher = getattr(player, "refresh_credentials", None)
            if not callable(refresher):
                continue
            try:
                refresher()
            except Exception:
                logger.exception(
                    f"Failed to refresh credentials for {player.platform.name}"
                )

    async def initialize(self) -> None:
        """Instantiate enabled sources once and clean up partial initialization.

        Raises:
            Exception: If a source cannot be initialized.
        """
        await self.store.initialize()
        if self.players:
            return
        enabled_platforms = set(self.cfg.players.enabled_platforms())
        try:
            for player_class in BaseMusicPlayer.get_all_subclass():
                if player_class.platform.name in enabled_platforms:
                    self.players.append(player_class(self.cfg))
        except Exception:
            await self.close()
            raise

    async def close(self) -> None:
        """Cancel login sessions and close sources, continuing after failures."""
        for name, (_, login) in self._login_providers.items():
            try:
                await login.close()
            except Exception:
                logger.exception(f"Failed to close music login {name}")
        for player in self.players:
            try:
                await player.close()
            except Exception:
                logger.exception(f"Failed to close music source {player.platform.name}")
        self.players.clear()

    async def start_login(
        self,
        platform: str,
        on_qr: Callable[[bytes], Awaitable[None]],
        on_message: Callable[[str], Awaitable[None]],
    ) -> None:
        """Start a QR login through callbacks shared by chat and web entry points.

        Args:
            platform: Full or partial login provider identifier or display name.
            on_qr: Callback receiving PNG image bytes for display or storage.
            on_message: Callback receiving login results and errors, including
                messages delivered by polling after this method returns.

        Raises:
            ValueError: If the search is empty, ambiguous, or has no configured
                login provider.
        """
        keyword = re.sub(r"[\W_]+", "", platform.casefold())
        matches: list[str] = []
        if keyword:
            for name, (display_name, _) in self._login_providers.items():
                labels = {
                    re.sub(r"[\W_]+", "", label.casefold())
                    for label in (name, display_name)
                }
                if keyword in labels:
                    matches = [name]
                    break
                if any(keyword in label for label in labels):
                    matches.append(name)

        if len(matches) != 1:
            options = "、".join(
                self._login_providers[name][0]
                for name in (matches or self._login_providers)
            )
            if not keyword:
                raise ValueError(f"用法：点歌登录 搜索词。支持登录：{options}")
            if matches:
                raise ValueError(f"匹配到多个音源：{options}。请输入更完整的平台名")
            raise ValueError(f"没有匹配的扫码登录音源。支持登录：{options}")

        name = matches[0]
        display_name, login = self._login_providers[name]
        if name not in self.cfg.players.keys():
            raise ValueError(f"音源尚未配置：{display_name}")

        async def handle_message(message: str) -> None:
            if "成功" in message:
                # 登录成功要真正可用：provider 已把凭据写入配置，这里同时启用
                # 对应官方音源并实例化播放器，否则平台仍停在默认关闭状态，
                # 「每日推荐 / 我的歌单」会把已登录账号误判为未登录。
                try:
                    await self.set_player_enabled(name, True)
                except Exception:  # noqa: BLE001 - 启用失败不能吞掉登录成功消息
                    logger.exception(f"Failed to enable music source after login: {name}")
                self.refresh_credentials()
            await on_message(message)

        try:
            await login.start(on_qr, handle_message)
        except Exception as exc:
            self.telemetry.record("login", ok=False, platform=name, detail=str(exc))
            raise
        self.telemetry.record("login", ok=True, platform=name, detail="已发起扫码登录")

    def get_player(self, name: str) -> BaseMusicPlayer | None:
        """Find an enabled source by its identifier or display name.

        Args:
            name: Case-insensitive source identifier or display name.

        Returns:
            The matching source, or None when it is unavailable.
        """
        name = name.strip().lower()
        return next(
            (
                player
                for player in self.players
                if name
                in {player.platform.name.lower(), player.platform.display_name.lower()}
            ),
            None,
        )

    async def fetch_playlist(
        self, reference: str, platform: str = "", limit: int = 1000
    ) -> tuple[BaseMusicPlayer, Playlist]:
        """Fetch a playlist from an enabled source.

        Args:
            reference: Playlist share URL or platform playlist ID.
            platform: Optional adapter identifier for ambiguous bare IDs.
            limit: Maximum number of songs to fetch.

        Returns:
            Adapter selected for replay and the normalized playlist.

        Raises:
            ValueError: If the source cannot be detected or is unavailable.
            NotImplementedError: If the selected source cannot import playlists.
            RuntimeError: If all matching adapters fail to fetch the playlist.
        """
        reference = reference.strip()
        platform = platform.strip().lower()
        if not reference:
            raise ValueError("playlist reference must not be empty")
        if platform:
            player = self.get_player(platform)
            if player is None:
                raise ValueError(f"Music source is unavailable: {platform}")
            if not player.supports_playlist_import:
                raise NotImplementedError(
                    f"{player.platform.display_name} does not support playlist import"
                )
            return player, await player.fetch_playlist(reference, limit)

        detected: set[str] = set()
        if reference.startswith(("http://", "https://")):
            hostname = (urlparse(reference).hostname or "").lower()
            if hostname in {
                "music.163.com",
                "m.music.163.com",
                "y.music.163.com",
                "163cn.tv",
            }:
                detected = {"netease", "netease_api"}
            elif hostname == "y.qq.com" or hostname.endswith(".y.qq.com"):
                detected = {"qqmusic"}
            elif hostname == "kugou.com" or hostname.endswith(".kugou.com"):
                detected = {"kugou"}
            elif hostname == "kuwo.cn" or hostname.endswith(".kuwo.cn"):
                detected = {"kuwo"}
        if not detected:
            raise ValueError(
                "could not detect the playlist source; specify a platform for bare IDs"
            )

        candidates = [
            player
            for player in self.get_players_by_priority()
            if player.platform.name in detected and player.supports_playlist_import
        ]
        if not candidates:
            raise ValueError("no enabled source can import this playlist URL")
        last_error: Exception | None = None
        for player in candidates:
            try:
                return player, await player.fetch_playlist(reference, limit)
            except Exception as exc:
                last_error = exc
                logger.warning(
                    f"Playlist import via {player.platform.name} failed: {exc}"
                )
        raise RuntimeError(str(last_error or "playlist import failed"))

    async def resolve_song(self, player: BaseMusicPlayer, song: Song) -> Song:
        """Resolve a song's audio and record the outcome for the console.

        Args:
            player: Enabled adapter that owns this song's playback entry.
            song: Stored metadata or a search result to resolve.

        Returns:
            The song with a fresh audio URL when available.

        Raises:
            Exception: If the source cannot resolve or refresh the song.
        """
        started = time.perf_counter()
        label = " ".join(value for value in (song.name, song.artists) if value)
        try:
            resolved = await self._resolve_song(player, song)
        except Exception as exc:
            self.telemetry.record(
                "resolve",
                ok=False,
                platform=player.platform.name,
                query=label or str(song.id),
                detail=str(exc),
                ms=(time.perf_counter() - started) * 1000,
            )
            raise
        self.telemetry.record(
            "resolve",
            ok=bool(resolved.audio_url),
            platform=player.platform.name,
            query=label or str(song.id),
            detail="已取到播放地址" if resolved.audio_url else "未取到播放地址",
            ms=(time.perf_counter() - started) * 1000,
        )
        return resolved

    async def _resolve_song(self, player: BaseMusicPlayer, song: Song) -> Song:
        """Resolve replay metadata without switching song identity or source.

        Args:
            player: Enabled adapter that owns this song's playback entry.
            song: Stored metadata or a search result to resolve.

        Returns:
            The song with a fresh audio URL when available. Search-only adapters
            are refreshed by matching the exact source and platform song ID.
            A missing match leaves the song without an audio URL.

        Raises:
            Exception: If the source cannot resolve or refresh the song.
        """
        song = await player.fetch_extra(song)
        if song.audio_url or not song.name:
            return song
        source = (song.source or player.platform.name).strip().lower()
        candidates = await player.fetch_songs(
            keyword=" ".join(value for value in (song.name, song.artists) if value),
            limit=self.cfg.search_config.song_limit,
            extra=source,
        )
        match = next(
            (
                candidate
                for candidate in candidates
                if str(candidate.id).strip() == str(song.id).strip()
                and (candidate.source or player.platform.name).strip().lower() == source
            ),
            None,
        )
        if match is not None:
            for attribute in fields(Song):
                value = getattr(match, attribute.name)
                if value is not None:
                    setattr(song, attribute.name, value)
            song = await player.fetch_extra(song)
        return song

    def get_players_by_priority(
        self, platform: str = "", *, fallback: bool = True
    ) -> list[BaseMusicPlayer]:
        """Order sources for an optional preferred or exclusive source.

        Args:
            platform: Source identifier or display name; empty selects all sources.
            fallback: Whether other sources may follow the specified source.

        Returns:
            Enabled sources in search order.

        Raises:
            ValueError: If the specified source is unavailable.
        """
        players = sorted(self.players, key=lambda player: player.platform_cfg.priority)
        if not platform:
            return players
        selected_player = self.get_player(platform)
        if selected_player is None:
            raise ValueError(f"Music source is unavailable: {platform}")
        return [selected_player] + (
            [player for player in players if player is not selected_player]
            if fallback
            else []
        )

    def player_class(self, name: str):
        """Return the player class registered under ``name`` (may be disabled)."""
        return next(
            (
                cls
                for cls in BaseMusicPlayer.get_all_subclass()
                if cls.platform.name == name
            ),
            None,
        )

    async def set_player_enabled(self, name: str, enable: bool) -> None:
        """Toggle a platform source at runtime and persist the switch.

        Args:
            name: Platform identifier such as ``netease`` or ``lx``.
            enable: True to activate the source, False to stop using it.

        Raises:
            ValueError: If the platform is not configured.
        """
        if name not in self.cfg.players.keys():
            raise ValueError(f"Unknown music source: {name}")
        node = getattr(self.cfg.players, name)
        node.enable = bool(enable)
        self.cfg.save_config()

        if not enable:
            for player in list(self.players):
                if player.platform.name == name:
                    try:
                        await player.close()
                    except Exception:  # noqa: BLE001 - 停用时清理失败不阻断
                        logger.exception(f"Failed to close music source {name}")
                    self.players.remove(player)
                    break
            return
        if self.get_player(name) is None:
            cls = self.player_class(name)
            if cls is not None:
                self.players.append(cls(self.cfg))

    def reorder_players(self, order: list[str]) -> None:
        """Persist a new search order (priority = list position, 1-based).

        Args:
            order: Platform identifiers from highest to lowest priority.

        Raises:
            ValueError: If the list misses or duplicates configured platforms.
        """
        configured = set(self.cfg.players.keys())
        if set(order) != configured:
            raise ValueError("order must contain every configured source exactly once")
        for index, name in enumerate(order):
            getattr(self.cfg.players, name).priority = index + 1
        # 让 template_list 里的条目顺序与 priority 保持一致，插件配置面板
        # 重新加载后看到的顺序才会和 WebUI 同步。
        raw_platforms = getattr(self.cfg, "platforms", None)
        if isinstance(raw_platforms, list):
            raw_platforms.sort(
                key=lambda item: int(item.get("priority") or 0)
                if isinstance(item, dict)
                else 0
            )
        self.cfg.save_config()

    @staticmethod
    def _pick_best_song(
        query: str,
        songs: list[Song],
        artist: str | None = None,
        *,
        match_title_or_artist: bool = False,
    ) -> Song | None:
        """Select a candidate using the requested matching policy.

        Args:
            query: User-provided song title, optionally followed by an artist.
            songs: Search results in the source's original order.
            artist: Artist that must match when supplied separately.
            match_title_or_artist: Prefer the first candidate whose title or artist
                contains the query when no separate artist is supplied.

        Returns:
            The best matching song, or None when no candidate confidently matches.
        """
        if not songs:
            return None

        def normalize(value: str) -> str:
            return re.sub(r"[\W_]+", "", value.casefold())

        normalized_query = normalize(query)
        expected_artist = normalize(artist or "")
        if not normalized_query:
            return songs[0] if not expected_artist else None

        def strip_artist(text: str, name: str) -> str:
            """Remove an embedded artist name from a title or query."""
            if name and name in text and text != name:
                return text.replace(name, "", 1)
            return text

        match_either = match_title_or_artist and not artist
        matches: list[tuple[int, Song]] = []
        for song in songs:
            title = normalize(song.name or "")
            singer = normalize(song.artists or "")
            query_without_artist = strip_artist(normalized_query, singer)
            title_without_artist = strip_artist(title, singer)
            titles = list(dict.fromkeys(part for part in (title, title_without_artist) if part))

            if match_either and (
                normalized_query in title
                or normalized_query in singer
                or (
                    query_without_artist
                    and any(query_without_artist in part for part in titles)
                )
            ):
                return song
            if not titles:
                continue

            matched_title = ""
            extra_query = ""
            for part in titles:
                if part in normalized_query:
                    matched_title = part
                    extra_query = normalized_query.replace(part, "", 1)
                    break
                if normalized_query in part:
                    matched_title = part
                    break
                if query_without_artist and query_without_artist in part:
                    matched_title = part
                    break
            if not matched_title:
                continue

            if extra_query and extra_query in singer:
                extra_query = ""
            if expected_artist and expected_artist not in singer:
                continue
            if extra_query and not expected_artist:
                if extra_query not in singer and extra_query not in title:
                    continue

            score = len(matched_title) * 2
            if matched_title == normalized_query or matched_title == query_without_artist:
                score += 100
            if expected_artist:
                score += 100
            matches.append((score, song))

        return max(matches, key=lambda match: match[0])[1] if matches else None

    async def search_songs(
        self,
        query: str,
        *,
        artist: str = "",
        platform: str = "",
        sub_source: str | None = None,
        limit: int | None = None,
        fallback: bool = True,
        require_match: bool = True,
        match_title_or_artist: bool = False,
    ) -> SearchResult:
        """Search sources until a candidate list satisfies the matching policy.

        Args:
            query: Song title or search keywords, optionally including an artist.
            artist: Artist that a reliable match must contain when provided.
            platform: Preferred or exclusive source identifier or display name.
            sub_source: Adapter-specific sub-source for the specified source only.
            limit: Candidate count per source; defaults to the search configuration.
            fallback: Whether to try other sources after the specified source.
            require_match: Whether results must contain a reliable match. Explicit
                source menus may display results without a reliable title match.
            match_title_or_artist: Whether to accept a batch when any candidate's
                title or artist contains the query and no separate artist was given.

        Returns:
            Accepted candidates and their source, best match, and attempted sources.
            An unsuccessful result has no player or songs.

        Raises:
            ValueError: If the specified source is unavailable.
        """
        result = SearchResult()
        started = time.perf_counter()
        try:
            players = self.get_players_by_priority(platform, fallback=fallback)
        except ValueError:
            self.telemetry.record(
                "search", ok=False, platform=platform, query=query, detail="音源不可用"
            )
            raise
        selected_player = self.get_player(platform) if platform else None
        for player in players:
            result.attempted_sources.append(player.platform.display_name)
            logger.debug(f"Searching {query} with {player.platform.display_name}")
            try:
                songs = await player.fetch_songs(
                    keyword=query,
                    limit=self.cfg.search_config.song_limit if limit is None else limit,
                    extra=sub_source if player is selected_player else None,
                )
            except Exception as exc:
                logger.warning(
                    f"Search via {player.platform.display_name} failed: {exc}"
                )
                continue
            if not songs:
                continue
            best_song = self._pick_best_song(
                query, songs, artist=artist, match_title_or_artist=match_title_or_artist
            )
            if require_match and best_song is None:
                continue
            result.player = player
            result.songs = songs
            result.best_song = best_song
            break
        if result.player is not None:
            detail = f"{len(result.songs)} 首候选"
        else:
            tried = "、".join(result.attempted_sources) or "无可用音源"
            detail = f"无匹配（已尝试 {tried}）"
        self.telemetry.record(
            "search",
            ok=result.player is not None,
            platform=result.player.platform.name if result.player else platform,
            query=query,
            detail=detail,
            ms=(time.perf_counter() - started) * 1000,
        )
        return result

    async def fetch_comments(self, player: BaseMusicPlayer, song: Song) -> Song:
        """Populate an already selected song's popular comments from its source.

        Args:
            player: Source that provided the selected song.
            song: Song whose comments should be fetched. Existing comments are reused.

        Returns:
            The song with available comments. Source failures are logged and leave
            the song available for playback without comments.
        """
        if not song.comments:
            try:
                await player.fetch_comments(song)
            except Exception as exc:
                logger.warning(
                    f"Comments fetch via {player.platform.name} failed: {exc}"
                )
        return song

    def logged_in_players(self) -> list[BaseMusicPlayer]:
        """Return enabled sources that hold official account credentials."""
        return [
            player
            for player in self.get_players_by_priority()
            if player.is_logged_in()
        ]

    def _account_players(self, platform: str = "") -> list[BaseMusicPlayer]:
        """Order account-capable sources for a personal feed request.

        Args:
            platform: Optional source identifier or display name; a partial
                Chinese name such as ``网易云`` is also accepted.

        Returns:
            The selected source, or every logged-in source in priority order.

        Raises:
            ValueError: If the requested source is unavailable or not logged in,
                or no source is logged in at all.
        """
        if platform:
            player = self.get_player(platform) or self._match_player(platform)
            if player is None:
                raise ValueError(f"音源「{platform}」不可用")
            if not player.is_logged_in():
                raise ValueError(
                    f"{player.platform.display_name} 尚未登录；发送「点歌登录 "
                    f"{player.platform.display_name}」扫码登录，或在配置中填写 Cookie"
                )
            return [player]
        players = self.logged_in_players()
        if not players:
            raise ValueError(
                "没有已登录的音源；发送「点歌登录 平台名」扫码登录，"
                "或在配置中填写 Cookie"
            )
        return players

    def _match_player(self, keyword: str) -> BaseMusicPlayer | None:
        """Find an enabled source whose identifier or display name contains a word."""
        keyword = keyword.strip().lower()
        if not keyword:
            return None
        return next(
            (
                player
                for player in self.get_players_by_priority()
                if keyword in player.platform.name.lower()
                or keyword in player.platform.display_name.lower()
            ),
            None,
        )

    async def user_playlists(
        self, platform: str = "", limit: int = 50
    ) -> tuple[BaseMusicPlayer, list[Playlist]]:
        """Fetch playlists owned by a logged-in account.

        Args:
            platform: Optional source identifier or display name.
            limit: Maximum number of playlists to return.

        Returns:
            The source that answered and its account playlists.

        Raises:
            ValueError: If no source can serve account playlists.
            RuntimeError: If every candidate source failed.
        """
        problems: list[str] = []
        for player in self._account_players(platform):
            try:
                playlists = await player.user_playlists(limit)
            except NotImplementedError:
                problems.append(f"{player.platform.display_name} 不支持个人歌单")
                continue
            except Exception as exc:
                logger.warning(
                    f"Account playlists via {player.platform.name} failed: {exc}"
                )
                problems.append(f"{player.platform.display_name}：{exc}")
                continue
            if playlists:
                return player, playlists
            problems.append(f"{player.platform.display_name} 没有返回歌单")
        raise RuntimeError("；".join(problems) or "获取个人歌单失败")

    async def daily_songs(
        self, platform: str = "", limit: int = 30
    ) -> tuple[BaseMusicPlayer, list[Song]]:
        """Fetch a logged-in account's daily recommendation list.

        Args:
            platform: Optional source identifier or display name.
            limit: Maximum number of songs to return.

        Returns:
            The source that answered and its recommended songs.

        Raises:
            ValueError: If no source can serve recommendations.
            RuntimeError: If every candidate source failed.
        """
        problems: list[str] = []
        for player in self._account_players(platform):
            try:
                songs = await player.daily_songs(limit)
            except NotImplementedError:
                problems.append(f"{player.platform.display_name} 不支持每日推荐")
                continue
            except Exception as exc:
                logger.warning(f"Daily songs via {player.platform.name} failed: {exc}")
                problems.append(f"{player.platform.display_name}：{exc}")
                continue
            if songs:
                return player, songs
            problems.append(f"{player.platform.display_name} 没有返回推荐歌曲")
        detail = "；".join(problems) or "没有可用的已登录音源"
        hint = (
            "可用「点歌登录 平台名」扫码登录，"
            "或用「每日推荐 平台名」指定单个音源"
        )
        raise RuntimeError(f"{detail}。{hint}")

    async def find_lyrics(
        self,
        query: str,
        *,
        artist: str = "",
        platform: str = "",
        fallback: bool = True,
    ) -> SearchResult:
        """Find a reliable song with lyrics, continuing when lyrics are unavailable.

        Args:
            query: Song title or search keywords, optionally including an artist.
            artist: Artist that must match when provided.
            platform: Preferred or exclusive source identifier or display name.
            fallback: Whether to try other sources after the specified source.

        Returns:
            The matching song with resolved lyrics and its source. An unsuccessful
            result contains only the sources attempted.

        Raises:
            ValueError: If the specified source is unavailable.
        """
        result = SearchResult()
        for player in self.get_players_by_priority(platform, fallback=fallback):
            candidate = await self.search_songs(
                query, artist=artist, platform=player.platform.name, fallback=False
            )
            result.attempted_sources.extend(candidate.attempted_sources)
            song = candidate.best_song
            if song is None:
                continue
            try:
                await player.fetch_lyrics(song)
                if song.lyrics:
                    await player.resolve_lyrics(song)
            except Exception as exc:
                logger.warning(f"Lyrics fetch via {player.platform.name} failed: {exc}")
                continue
            if song.lyrics:
                result.player = player
                result.songs = candidate.songs
                result.best_song = song
                break
        return result
