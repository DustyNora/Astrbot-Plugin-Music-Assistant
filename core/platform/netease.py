"""网易云音乐官方 Web API 音源（支持 Cookie 登录）。"""

import json
import re
from typing import Any, ClassVar
from urllib.parse import parse_qs, urlencode, urlparse

from astrbot.api import logger

from ..config import PluginConfig
from ..model import Platform, Playlist, Song
from .base import BaseMusicPlayer

# 音质档位由低到高，用于逐级降级
LEVEL_ORDER: tuple[str, ...] = (
    "standard",
    "higher",
    "exhigh",
    "lossless",
    "hires",
    "surround",
    "master",
)

LEVEL_LABELS: dict[str, str] = {
    "standard": "128kbps",
    "higher": "192kbps",
    "exhigh": "320kbps",
    "lossless": "FLAC",
    "hires": "Hi-Res",
    "surround": "沉浸声",
    "master": "超清母带",
}

# 配置项取值 -> 官方接口 level
QUALITY_ALIASES: dict[str, str] = {
    "128": "standard",
    "128k": "standard",
    "standard": "standard",
    "192": "higher",
    "192k": "higher",
    "higher": "higher",
    "320": "exhigh",
    "320k": "exhigh",
    "exhigh": "exhigh",
    "flac": "lossless",
    "lossless": "lossless",
    "无损": "lossless",
    "hires": "hires",
    "hi-res": "hires",
    "24bit": "hires",
    "flac24bit": "hires",
    "surround": "surround",
    "atmos": "surround",
    "sky": "surround",
    "全景声": "surround",
    "沉浸声": "surround",
    "master": "master",
    "jymaster": "master",
    "母带": "master",
}


class NetEaseMusic(BaseMusicPlayer):
    """网易云音乐官方接口；填写 Cookie 后可解锁高音质、个人歌单与每日推荐。"""

    platform: ClassVar[Platform] = Platform(
        name="netease",
        display_name="网易云音乐",
    )
    supports_playlist_import = True

    API_URL = "https://music.163.com/api"
    HEADERS: ClassVar[dict[str, str]] = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        ),
        "Referer": "https://music.163.com",
        "Origin": "https://music.163.com",
        "Accept": "*/*",
    }
    ANONYMOUS_COOKIE = {"os": "pc", "appver": "2.9.7"}

    def __init__(self, config: PluginConfig):
        super().__init__(config)
        self._cookies = self.parse_cookies(self.platform_cfg.cookies)
        self._level = QUALITY_ALIASES.get(
            str(self.platform_cfg.quality or "").strip().lower(), "exhigh"
        )
        self._profile: dict[str, Any] | None = None

    # ---------- 登录态 ----------

    def is_logged_in(self) -> bool:
        return bool(self._cookies.get("MUSIC_U"))

    def refresh_credentials(self) -> None:
        self._cookies = self.parse_cookies(self.platform_cfg.cookies)
        self._profile = None

    @property
    def _csrf(self) -> str:
        return self._cookies.get("__csrf", "")

    def _request_cookies(self) -> dict[str, str]:
        return self._cookies or self.ANONYMOUS_COOKIE

    # ---------- 请求 helpers ----------

    async def _api(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        method: str = "GET",
    ):
        """Call an official NetEase web API endpoint.

        Args:
            path: Endpoint path beginning with ``/`` or a full URL.
            params: Query parameters appended to the URL.
            data: Form fields for POST requests.
            method: HTTP method.

        Returns:
            Decoded JSON payload, a text body, or None on failure.
        """
        url = path if path.startswith("http") else f"{self.API_URL}{path}"
        if params:
            url = f"{url}{'&' if '?' in url else '?'}{urlencode(params)}"
        payload = None
        if method.upper() == "POST":
            payload = dict(data or {})
            payload.setdefault("csrf_token", self._csrf)
        return await self._request(
            url,
            method=method,
            data=payload,
            headers=self.HEADERS,
            cookies=self._request_cookies(),
        )

    def _quality_chain(self) -> list[str]:
        """Build a descending quality chain from the configured level."""
        if self._level not in LEVEL_ORDER:
            return ["exhigh", "higher", "standard"]
        index = LEVEL_ORDER.index(self._level)
        return list(reversed(LEVEL_ORDER[: index + 1]))

    @staticmethod
    def _encode_type(level: str) -> str:
        if level in {"lossless", "hires", "surround", "master"}:
            return "flac"
        return "mp3"

    @staticmethod
    def _to_song(item: dict[str, Any]) -> Song | None:
        """Normalize a NetEase song object from search, detail, or feed payloads."""
        song_id = item.get("id")
        if not song_id:
            return None
        artists = item.get("ar") or item.get("artists") or []
        if isinstance(artists, list):
            names = "、".join(
                artist.get("name", "")
                for artist in artists
                if isinstance(artist, dict) and artist.get("name")
            )
        else:
            names = str(artists)
        album = item.get("al") or item.get("album") or {}
        cover = album.get("picUrl") if isinstance(album, dict) else None
        duration = item.get("dt") or item.get("duration")
        return Song(
            id=str(song_id),
            source="netease",
            card_type="163",
            name=item.get("name"),
            artists=names or None,
            duration=int(duration) if isinstance(duration, (int, float)) else None,
            cover_url=cover if isinstance(cover, str) else None,
            page_url=f"https://music.163.com/song?id={song_id}",
        )

    def _extract_songs(self, payload: Any) -> list[Song]:
        """Unwrap common NetEase response shapes into normalized songs."""
        for _ in range(3):
            if isinstance(payload, list):
                break
            if not isinstance(payload, dict):
                return []
            for key in ("songs", "dailySongs", "recommend", "data", "result"):
                value = payload.get(key)
                if isinstance(value, (list, dict)) and value:
                    payload = value
                    break
            else:
                return []
        if not isinstance(payload, list):
            return []
        return [
            song
            for song in (
                self._to_song(item) for item in payload if isinstance(item, dict)
            )
            if song is not None
        ]

    # ---------- 搜索 ----------

    async def fetch_songs(
        self, keyword: str, limit: int = 5, extra: str | None = None
    ) -> list[Song]:
        """Search songs through the official cloud search endpoint."""
        del extra
        result = await self._api(
            "/cloudsearch/pc",
            method="POST",
            data={"s": keyword, "type": "1", "limit": str(limit), "offset": "0"},
        )
        body = result.get("result") if isinstance(result, dict) else None
        songs = self._extract_songs(body)
        if not songs:
            logger.warning(f"网易云搜索无结果或返回异常：{keyword}")
        return songs[:limit]

    # ---------- 播放地址 ----------

    async def fetch_extra(self, song: Song) -> Song:
        """Resolve a playable URL, degrading quality until one is available."""
        if song.audio_url or not song.id:
            return song

        ids = json.dumps([str(song.id)])
        last_code: Any = None
        for level in self._quality_chain():
            result = await self._api(
                "/song/enhance/player/url/v1",
                params={
                    "ids": ids,
                    "level": level,
                    "encodeType": self._encode_type(level),
                },
            )
            data = result.get("data") if isinstance(result, dict) else None
            item = data[0] if isinstance(data, list) and data else None
            if not isinstance(item, dict):
                continue
            last_code = item.get("code")
            if item.get("freeTrialInfo"):
                logger.warning(f"网易云《{song.name}》在 {level} 档仅返回试听片段，跳过")
                continue
            url = item.get("url")
            if not isinstance(url, str) or not url:
                continue
            song.audio_url = url.replace("http://", "https://", 1)
            bitrate = item.get("br")
            if isinstance(bitrate, (int, float)) and not isinstance(bitrate, bool):
                # 平台可能把无损请求降级成 320k，按真实码率标注音质
                song.quality = (
                    "FLAC" if bitrate >= 900000 else f"{round(bitrate / 1000)}kbps"
                )
            else:
                song.quality = LEVEL_LABELS.get(level)
            if level != self._level:
                logger.info(f"网易云《{song.name}》已降级到 {song.quality} 播放")
            return song

        logger.warning(
            f"网易云未取到《{song.name}》的播放地址"
            f"（code={last_code}，登录状态：{'已登录' if self.is_logged_in() else '未登录'}）"
        )
        await self._fill_detail(song)
        return song

    async def _fill_detail(self, song: Song) -> None:
        """Fill missing cover and duration from the song detail endpoint."""
        if song.cover_url and song.duration:
            return
        result = await self._api("/song/detail", params={"ids": json.dumps([song.id])})
        songs = result.get("songs") if isinstance(result, dict) else None
        if isinstance(songs, list) and songs and isinstance(songs[0], dict):
            detail = self._to_song(songs[0])
            if detail is None:
                return
            song.cover_url = song.cover_url or detail.cover_url
            song.duration = song.duration or detail.duration
            song.artists = song.artists or detail.artists

    # ---------- 歌词 / 评论 ----------

    async def fetch_lyrics(self, song: Song) -> Song:
        """Fetch the original lyric text for a song."""
        if song.lyrics or not song.id:
            return song
        result = await self._api(
            "/song/lyric", params={"id": song.id, "lv": "-1", "kv": "-1", "tv": "-1"}
        )
        if isinstance(result, dict):
            lyric = result.get("lrc")
            text = lyric.get("lyric") if isinstance(lyric, dict) else None
            if isinstance(text, str) and text.strip():
                song.lyrics = text
        return song

    async def fetch_comments(self, song: Song) -> Song:
        """Fetch hot comments for a song."""
        if song.comments or not song.id:
            return song
        result = await self._api(
            f"/v1/resource/hotcomments/R_SO_4_{song.id}",
            params={"limit": "20", "offset": "0"},
        )
        comments = result.get("hotComments") if isinstance(result, dict) else None
        if isinstance(comments, list) and comments:
            song.comments = comments
        return song

    # ---------- 歌单 ----------

    @staticmethod
    def _playlist_id(reference: str) -> str:
        """Extract a numeric playlist ID from an ID or NetEase share link."""
        value = reference.strip()
        if value.isdigit():
            return value
        parsed = urlparse(value)
        if parsed.scheme in {"http", "https"}:
            fragment = parsed.fragment
            queries = [parsed.query]
            if "?" in fragment:
                fragment, _, tail = fragment.partition("?")
                queries.append(tail)
            for query in queries:
                for key in ("id", "playlistId", "disstid"):
                    found = parse_qs(query).get(key, [""])[0]
                    if found.isdigit():
                        return found
            match = re.search(r"/playlist/(\d+)", f"{parsed.path}/{fragment}")
            if match:
                return match.group(1)
        match = re.fullmatch(r"\D*(\d{5,})\D*", value)
        return match.group(1) if match else ""

    async def _song_detail(self, ids: list[str], limit: int) -> list[Song]:
        """Fetch songs in batches of 200 through the detail endpoint."""
        songs: list[Song] = []
        for start in range(0, min(len(ids), limit), 200):
            chunk = ids[start : start + 200]
            result = await self._api(
                "/song/detail", params={"ids": json.dumps(chunk)}
            )
            items = result.get("songs") if isinstance(result, dict) else None
            if isinstance(items, list):
                songs.extend(self._extract_songs(items))
        return songs[:limit]

    async def fetch_playlist(self, reference: str, limit: int = 1000) -> Playlist:
        """Fetch a public NetEase playlist."""
        playlist_id = self._playlist_id(reference)
        if not playlist_id:
            raise ValueError("无法识别的网易云歌单 ID 或链接")
        if not 1 <= limit <= 1000:
            raise ValueError("歌单导入数量必须在 1 到 1000 之间")

        result = await self._api(
            "/v6/playlist/detail",
            params={"id": playlist_id, "n": "1000", "s": "0"},
        )
        metadata = result.get("playlist") if isinstance(result, dict) else None
        if not isinstance(metadata, dict):
            raise RuntimeError("网易云歌单详情返回异常")

        tracks = metadata.get("tracks") or []
        songs = self._extract_songs(tracks)[:limit]
        track_ids = [
            str(item.get("id"))
            for item in metadata.get("trackIds") or []
            if isinstance(item, dict) and item.get("id")
        ]
        if len(songs) < min(len(track_ids), limit):
            songs = await self._song_detail(track_ids, limit) or songs
        if not songs:
            raise RuntimeError("网易云歌单为空或不可访问")

        creator = metadata.get("creator")
        return Playlist(
            id=playlist_id,
            source=self.platform.name,
            name=str(metadata.get("name") or f"网易云歌单 {playlist_id}"),
            songs=songs,
            cover_url=metadata.get("coverImgUrl"),
            creator=creator.get("nickname") if isinstance(creator, dict) else None,
            description=metadata.get("description"),
        )

    # ---------- 账号 ----------

    async def _account(self) -> dict[str, Any]:
        """Load and cache the logged-in NetEase profile.

        Raises:
            RuntimeError: If no valid login cookie is configured.
        """
        if self._profile:
            return self._profile
        if not self.is_logged_in():
            raise RuntimeError("未登录网易云，请在配置中填写 Cookie（需包含 MUSIC_U）")
        result = await self._api("/nuser/account/get")
        profile = result.get("profile") if isinstance(result, dict) else None
        if not isinstance(profile, dict) or not profile.get("userId"):
            raise RuntimeError("网易云 Cookie 已失效，请重新获取")
        self._profile = profile
        return profile

    async def user_playlists(self, limit: int = 50) -> list[Playlist]:
        """List playlists owned or collected by the logged-in account."""
        profile = await self._account()
        result = await self._api(
            "/user/playlist",
            params={"uid": profile["userId"], "limit": str(limit), "offset": "0"},
        )
        items = result.get("playlist") if isinstance(result, dict) else None
        if not isinstance(items, list):
            raise RuntimeError("网易云账号歌单返回异常")
        playlists: list[Playlist] = []
        for item in items[:limit]:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            creator = item.get("creator")
            playlists.append(
                Playlist(
                    id=str(item["id"]),
                    source=self.platform.name,
                    name=str(item.get("name") or item["id"]),
                    songs=[],
                    cover_url=item.get("coverImgUrl"),
                    creator=creator.get("nickname")
                    if isinstance(creator, dict)
                    else profile.get("nickname"),
                    description=(
                        f"{item.get('trackCount')} 首"
                        if item.get("trackCount") is not None
                        else None
                    ),
                )
            )
        return playlists

    async def daily_songs(self, limit: int = 30) -> list[Song]:
        """Fetch the account's daily recommendation list."""
        await self._account()
        for path in ("/v2/discovery/recommend/songs", "/v1/discovery/recommend/songs"):
            result = await self._api(path)
            songs = self._extract_songs(result)
            if songs:
                return songs[:limit]
            if isinstance(result, dict) and result.get("code") not in (200, None):
                logger.warning(f"网易云每日推荐返回 code={result.get('code')}")
        return []

    async def account_name(self) -> str:
        """Return the logged-in nickname, or an empty string when anonymous."""
        try:
            profile = await self._account()
        except RuntimeError:
            return ""
        return str(profile.get("nickname") or profile.get("userId") or "")
