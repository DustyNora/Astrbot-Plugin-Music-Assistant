import asyncio
import hashlib
import json
import os
import time
import uuid
from abc import ABC, abstractmethod
from pathlib import Path
from typing import ClassVar
from urllib.parse import urlparse

import aiofiles
import aiohttp

from astrbot.api import logger

from ..audio_tools import (
    probe_duration,
    sniff_audio_format,
    sniff_audio_header,
    suffix_for_format,
)
from ..config import MusicPlayerItem, PluginConfig
from ..model import Platform, Playlist, Song


class BaseMusicPlayer(ABC):
    """
    全功能音乐平台基类 + HTTP 支持
    子类必须实现：
    - platform: 平台信息（包含名称和显示名称)
    - fetch_songs: 获取歌曲列表
    """

    _registry: ClassVar[list[type["BaseMusicPlayer"]]] = []
    """ 存储所有已注册的 MusicPlatform 类 """

    platform: ClassVar[Platform]
    """ 平台信息（包含名称和显示名称） """
    supported_audio_qualities: ClassVar[tuple[str, ...]] = ("standard",)
    """Audio quality identifiers supported by this platform."""
    supports_playlist_import: ClassVar[bool] = False
    """Whether this adapter can import a remote playlist."""
    platform_cfg: MusicPlayerItem

    HEADERS = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        )
    }

    # 各平台 CDN 会校验来源页，缺 Referer 时音频地址直接 403
    REFERER_HOSTS: ClassVar[tuple[tuple[str, str], ...]] = (
        ("music.126.net", "https://music.163.com/"),
        ("music.163.com", "https://music.163.com/"),
        ("kugou.com", "https://www.kugou.com/"),
        ("kuwo.cn", "https://www.kuwo.cn/"),
        ("qqmusic.qq.com", "https://y.qq.com/"),
        ("qq.com", "https://y.qq.com/"),
        ("migu.cn", "https://music.migu.cn/"),
        ("bilivideo.com", "https://www.bilibili.com/"),
        ("bilibili.com", "https://www.bilibili.com/"),
    )

    AUDIO_CACHE_MAX_BYTES = 300 * 1024 * 1024
    """音频缓存目录的体积上限，超出后按最旧优先清理。"""
    AUDIO_CACHE_MAX_FILES = 80
    """音频缓存目录的文件数上限，防止大量短音频撑爆句柄。"""
    AUDIO_CACHE_SUFFIXES: ClassVar[tuple[str, ...]] = (
        ".mp3", ".flac", ".m4a", ".aac", ".ogg", ".opus", ".wav", ".amr", ".silk", ".aiff",
    )
    """音频缓存文件可能的后缀，与 audio_tools 的格式后缀表保持一致。"""

    AUDIO_PROBE_BYTES = 2048
    """下载前只拉这么多字节，用来校验状态码与音频头。"""
    AUDIO_PROBE_ENABLED = True
    """总开关：离线测试或特殊网关需要跳过预检时置 False。"""
    AUDIO_PROBE_TIMEOUT = 6.0
    """可播放性校验的总超时；校验只是拦截死链，宁可放弃也不拖慢点歌。"""
    AUDIO_PROBE_TTL = 120.0
    """校验结果缓存时长：解析与下载常前后脚发生，避免重复请求。"""
    REJECT_STATUS = frozenset({401, 402, 403, 404, 405, 410, 451})
    """这些状态码说明链接已失效/无权限/受版权限制，直接判为不可播。"""
    REJECT_CONTENT_TYPES = (
        "text/html",
        "application/json",
        "application/xml",
        "text/xml",
        "text/plain",
    )
    """返回网页/接口错误体而不是音频，通常意味着被拦截或地址过期。"""

    def __init__(self, config: PluginConfig):
        self.cfg = config
        self.platform_cfg = getattr(config.players, self.platform.name)
        self.session: aiohttp.ClientSession | None = None
        self._owns_session = False

    def __init_subclass__(cls, **kwargs):
        """自动注册子类到 _registry"""
        super().__init_subclass__(**kwargs)
        if ABC not in cls.__bases__:  # 跳过抽象类
            BaseMusicPlayer._registry.append(cls)

    @classmethod
    def get_all_subclass(cls) -> list[type["BaseMusicPlayer"]]:
        """获取所有已注册的 Parser 类"""
        return cls._registry

    # ---------- 子类必须实现 ----------

    @abstractmethod
    async def fetch_songs(
        self, keyword: str, limit: int, extra: str | None = None
    ) -> list[Song]:
        """
        搜索歌曲
        :param keyword: 搜索关键字
        :param limit: 搜索数量
        :param extra: 额外参数
        """
        raise NotImplementedError

    # ---------- 可复用方法 ----------
    async def fetch_playlist(self, reference: str, limit: int = 1000) -> Playlist:
        """Fetch a remote playlist when the adapter supports it.

        Args:
            reference: Platform playlist ID or a recognized share URL.
            limit: Maximum number of songs to return.

        Returns:
            Normalized playlist metadata and songs.

        Raises:
            NotImplementedError: If this adapter has no playlist integration.
        """
        del reference, limit
        raise NotImplementedError(
            f"{self.platform.display_name} does not support playlist import"
        )

    # ---------- 账号相关（子类按需覆盖） ----------

    def is_logged_in(self) -> bool:
        """Whether an official account credential is available.

        Returns:
            True when the configured credentials allow account-level requests.
        """
        return False

    def refresh_credentials(self) -> None:
        """Reload cached credentials after a QR login updates the config."""
        return None

    async def user_playlists(self, limit: int = 50) -> list[Playlist]:
        """List playlists owned by the configured account.

        Args:
            limit: Maximum number of playlists to return.

        Returns:
            Account playlists without their songs.

        Raises:
            NotImplementedError: If this adapter has no account integration.
        """
        del limit
        raise NotImplementedError(
            f"{self.platform.display_name} does not support account playlists"
        )

    async def daily_songs(self, limit: int = 30) -> list[Song]:
        """Fetch the account's personal daily recommendations.

        Args:
            limit: Maximum number of songs to return.

        Returns:
            Recommended songs for the current day.

        Raises:
            NotImplementedError: If this adapter has no recommendation feed.
        """
        del limit
        raise NotImplementedError(
            f"{self.platform.display_name} does not support daily recommendations"
        )

    @staticmethod
    def parse_cookies(cookie: str | None) -> dict[str, str]:
        """Parse a pasted browser cookie header into a name/value mapping.

        Args:
            cookie: Raw ``a=1; b=2`` header, optionally spanning multiple lines.

        Returns:
            Cookie values keyed by name; empty names are skipped.
        """
        values: dict[str, str] = {}
        for item in (cookie or "").replace("\r", "").replace("\n", ";").split(";"):
            key, separator, value = item.strip().partition("=")
            if separator and key.strip():
                values[key.strip()] = value.strip()
        return values

    @abstractmethod
    async def fetch_extra(self, song: Song) -> Song:
        """Fetch platform-specific metadata required for sending a song.

        Args:
            song: Song whose metadata should be completed.

        Returns:
            The song with platform-specific metadata populated.

        Raises:
            NotImplementedError: If a platform does not implement metadata fetching.
        """
        raise NotImplementedError

    @abstractmethod
    async def fetch_comments(self, song: Song) -> Song:
        """Fetch platform-specific popular comments for a song.

        Args:
            song: Song whose comments should be fetched.

        Returns:
            The song with comments populated when available.

        Raises:
            NotImplementedError: If a platform does not implement comments.
        """
        raise NotImplementedError

    @abstractmethod
    async def fetch_lyrics(self, song: Song) -> Song:
        """Fetch platform-specific lyrics for a song.

        Args:
            song: Song whose lyrics should be fetched.

        Returns:
            The song with lyrics populated when available.

        Raises:
            NotImplementedError: If a platform does not implement lyrics.
        """
        raise NotImplementedError

    async def resolve_lyrics(self, song: Song) -> Song:
        """将歌词 URL 解析为歌词正文。"""
        lyrics = song.lyrics.strip() if isinstance(song.lyrics, str) else ""
        if not lyrics.startswith(("http://", "https://")):
            return song

        try:
            async with self._get_session().get(
                lyrics,
                headers=self.HEADERS,
                proxy=self.platform_cfg.proxy or None,
            ) as resp:
                if resp.status != 200:
                    logger.warning(f"歌词 URL 请求返回 {resp.status}: {lyrics}")
                    return song

                content = (await resp.text()).strip("\ufeff").strip()
                logger.debug(f"已成功解析歌词URL: {lyrics}")
                if content:
                    song.lyrics = content
        except Exception as e:
            logger.warning(f"{self.__class__.__name__} resolve_lyrics 失败: {e}")

        return song

    async def download_cover(self, url: str) -> bytes | None:
        """Download a cover image using this platform's configured proxy.

        Args:
            url: Cover image URL.

        Returns:
            Image bytes, or None if the download fails.
        """
        try:
            async with self._get_session().get(
                url, proxy=self.platform_cfg.proxy or None
            ) as response:
                if response.status != 200:
                    logger.warning(f"封面下载失败，HTTP 状态码：{response.status}")
                    return None
                return await response.read()
        except Exception as e:
            logger.warning(f"封面下载失败: {e}")
            return None

    # ---------- 可播放性校验 ----------

    def _probe_cache(self) -> dict[str, tuple[float, bool, str]]:
        """取可播放性校验缓存（按 URL），实例上没有时懒创建。"""
        cache = getattr(self, "_audio_probe_cache", None)
        if not isinstance(cache, dict):
            cache = {}
            self._audio_probe_cache = cache
        return cache

    async def probe_audio_url(
        self, url: str, *, force: bool = False
    ) -> tuple[bool, str]:
        """只拉取前 2 KB，校验状态码与音频头，判断链接是否真的能播。

        解析出来的地址经常是「HTTP 200 + 一段网页」或者直接 403/404：
        真下载要等 curl 把整页错误体拉完才失败，既慢又会挡住后续换源。
        这里先探一次，命中 401/402/403/404/410/451 或返回 HTML/JSON 就判定
        不可播，交给上层立刻换音源。

        校验本身出错（DNS、超时、代理异常）不算不可播——那可能是本机网络
        抖动，直接放行让正常下载链路去重试，避免把能放的歌误杀。

        Args:
            url: 待校验的音频地址。
            force: 为 True 时忽略缓存结果强制重新探测。

        Returns:
            ``(是否可播放, 原因)``；放行时原因为空串。
        """
        url = (url or "").strip()
        if not url:
            return False, "地址为空"
        if not self.AUDIO_PROBE_ENABLED:
            return True, ""

        now = time.monotonic()
        cache = self._probe_cache()
        cached = cache.get(url)
        if cached and not force and cached[0] > now:
            return cached[1], cached[2]

        ok, reason = await self._probe_once(url)
        if len(cache) >= 128:
            # 先淘汰已过期项，仍超限再按插入顺序淘汰最旧项，避免整表清空
            expired = [key for key, entry in cache.items() if entry[0] <= now]
            for key in expired:
                cache.pop(key, None)
            while len(cache) >= 128:
                cache.pop(next(iter(cache)))
        cache[url] = (now + self.AUDIO_PROBE_TTL, ok, reason)
        return ok, reason

    async def _probe_once(self, url: str) -> tuple[bool, str]:
        """执行一次 2 KB 探测，网络异常按「放行」处理。"""
        headers = self._download_headers(url)
        headers["Range"] = f"bytes=0-{self.AUDIO_PROBE_BYTES - 1}"
        try:
            async with self._get_session().get(
                url,
                headers=headers,
                proxy=self.platform_cfg.proxy or None,
                timeout=aiohttp.ClientTimeout(
                    total=self.AUDIO_PROBE_TIMEOUT,
                    sock_read=self.AUDIO_PROBE_TIMEOUT,
                ),
            ) as response:
                if response.status in self.REJECT_STATUS:
                    return False, f"HTTP {response.status}"
                if response.status >= 400:
                    return False, f"HTTP {response.status}"
                content_type = (response.headers.get("Content-Type") or "").lower()
                if any(kind in content_type for kind in self.REJECT_CONTENT_TYPES):
                    return False, f"返回 {content_type.split(';')[0]} 而非音频"

                head = await response.content.read(self.AUDIO_PROBE_BYTES)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 校验失败不阻塞正常下载
            logger.debug(f"音频可播放性校验跳过（{type(exc).__name__}）：{url[:80]}")
            return True, ""

        if not head:
            return False, "返回内容为空"
        if sniff_audio_header(head):
            return True, ""
        stripped = head.lstrip()[:1]
        if stripped in (b"<", b"{"):
            return False, "返回网页/错误体"
        # 只有已识别的音频签名才作为可播放地址放行；未知二进制同样可能是
        # 代理错误页、鉴权响应或截断内容，继续严格交由上层切换音源。
        return False, "音频头无法识别"

    async def download_audio(
        self, song: Song, quality: str | None = None
    ) -> Path | None:
        """Download a song's audio to the shared temp directory.

        成功下载的音频按「平台 + 歌曲 ID + 链接指纹」缓存，同一首歌重复点播
        直接复用本地文件，不再走一遍解析 + 下载；缓存超出体积/数量上限时
        按最旧优先清理。不同音质解析出的链接不同，天然落在不同缓存条目。

        下载前先用 :meth:`probe_audio_url` 拉前 2 KB 校验一次：403/404、
        版权限制、错误页都在这里被拦下并返回 None，让上层立刻换源。

        Args:
            song: Song whose resolved audio URL should be downloaded.
            quality: Requested audio quality, when supported by the platform.

        Returns:
            Path to the downloaded file, or None if the download fails.
        """
        del quality
        if not song.audio_url:
            return None

        cache_dir = self.cfg.temp_dir / "audio_cache"
        cached = self._audio_cache_lookup(song, cache_dir)
        if cached is not None:
            logger.debug(f"命中音频缓存：{cached.name}")
            return cached

        playable, reason = await self.probe_audio_url(song.audio_url)
        if not playable:
            logger.warning(f"音频地址不可播放（{reason}），交由上层换源：{song.name}")
            return None

        self.cfg.temp_dir.mkdir(parents=True, exist_ok=True)
        part_path = self.cfg.temp_dir / f"{uuid.uuid4().hex}.part"
        expected_ms = song.duration or 0
        attempt_limit = 3

        for attempt in range(1, attempt_limit + 1):
            ok, reason = await self._download_to(song.audio_url, part_path)
            if not ok:
                part_path.unlink(missing_ok=True)
                logger.warning(
                    f"歌曲下载失败（第 {attempt}/{attempt_limit} 次）：{reason or '未知原因'}"
                )
                if attempt >= attempt_limit:
                    return None
                await asyncio.sleep(0.4 * attempt)
                continue

            # 服务端经常先返回 200 再提前断开，靠 Content-Length 抓不到，
            # 这里再用真实时长兜底校验，避免把半首歌当成完整文件发出去。
            if expected_ms:
                duration = await probe_duration(part_path)
                if duration and duration * 1000 < expected_ms * 0.9:
                    logger.warning(
                        f"歌曲下载不完整：期望约 {expected_ms / 1000:.0f} 秒，"
                        f"实际 {duration:.0f} 秒，准备重试"
                    )
                    part_path.unlink(missing_ok=True)
                    if attempt >= attempt_limit:
                        return None
                    await asyncio.sleep(0.4 * attempt)
                    continue

            suffix = suffix_for_format(sniff_audio_format(part_path))
            cache_dir.mkdir(parents=True, exist_ok=True)
            file_path = cache_dir / self._audio_cache_name(song, suffix)
            part_path.replace(file_path)
            self._prune_audio_cache(cache_dir)
            logger.debug(f"歌曲下载完成，缓存于：{file_path}")
            return file_path

        return None

    def _audio_cache_name(self, song: Song, suffix: str) -> str:
        """构造音频缓存文件名：平台 + 歌曲 ID + 链接指纹，保证同名同内容。"""
        url_hash = hashlib.md5((song.audio_url or "").encode()).hexdigest()[:8]
        song_id = self._sanitize_cache_id(song.id)
        return f"audio_{self.platform.name}_{song_id}_{url_hash}{suffix}"

    @staticmethod
    def _sanitize_cache_id(song_id: str | None) -> str:
        """歌曲 ID 可能带有路径分隔符，统一替换，避免生成子目录或跨平台行为不一致。"""
        return (song_id or "unknown").replace("/", "_").replace("\\", "_")[:60]

    def _audio_cache_lookup(self, song: Song, cache_dir: Path) -> Path | None:
        """查找已缓存的音频文件；不存在或为空时返回 None。

        按「平台 + 歌曲 ID + 链接指纹」精确匹配：同一首歌换了解析链接
        （链接过期重新解析）或请求了不同音质时，不会命中旧条目。
        缓存文件名由 :meth:`_audio_cache_name` 生成，后缀只可能是已知格式，
        因此直接按候选后缀逐个探测，无需扫描整个缓存目录。
        """
        if not (song.id and song.audio_url):
            return None
        url_hash = hashlib.md5(song.audio_url.encode()).hexdigest()[:8]
        song_id = self._sanitize_cache_id(song.id)
        prefix = f"audio_{self.platform.name}_{song_id}_{url_hash}"
        for suffix in self.AUDIO_CACHE_SUFFIXES:
            try:
                cached = cache_dir / f"{prefix}{suffix}"
                if cached.is_file() and cached.stat().st_size > 0:
                    return cached
            except OSError:
                continue
        return None

    def _prune_audio_cache(self, cache_dir: Path) -> None:
        """缓存超出体积/数量上限时，按修改时间从旧到新清理。"""
        try:
            with os.scandir(cache_dir) as iterator:
                entries: list[tuple[str, int, float]] = []
                total = 0
                for entry in iterator:
                    if not entry.name.startswith("audio_"):
                        continue
                    try:
                        if not entry.is_file():
                            continue
                        stat = entry.stat()
                    except OSError:
                        continue
                    entries.append((entry.path, stat.st_size, stat.st_mtime))
                    total += stat.st_size
        except OSError:
            return
        max_files = self.AUDIO_CACHE_MAX_FILES
        max_bytes = self.AUDIO_CACHE_MAX_BYTES
        if len(entries) <= max_files and total <= max_bytes:
            return
        entries.sort(key=lambda item: item[2])
        remaining = len(entries)
        for path, size, _mtime in entries:
            if remaining <= max_files and total <= max_bytes:
                break
            try:
                os.unlink(path)
            except OSError:
                continue
            total -= size
            remaining -= 1
            logger.debug(f"清理音频缓存：{path}")

    def _download_headers(self, url: str) -> dict[str, str]:
        """补齐音频下载请求头，按 CDN 域名带上来源页。"""
        headers = dict(self.HEADERS)
        host = urlparse(url).netloc.lower()
        for suffix, referer in self.REFERER_HOSTS:
            if host == suffix or host.endswith(f".{suffix}"):
                headers["Referer"] = referer
                headers["Origin"] = referer.rstrip("/")
                break
        return headers

    async def _download_to(self, url: str, file_path: Path) -> tuple[bool, str]:
        """把 URL 内容完整写入目标文件。

        Args:
            url: 音频地址。
            file_path: 写入目标（通常是 .part 临时文件）。

        Returns:
            ``(是否成功, 失败原因)``。
        """
        try:
            async with self._get_session().get(
                url,
                headers=self._download_headers(url),
                proxy=self.platform_cfg.proxy or None,
                timeout=aiohttp.ClientTimeout(total=180, sock_read=60),
            ) as response:
                if response.status != 200:
                    return False, f"HTTP {response.status}"
                expected_size = None
                expected = response.headers.get("Content-Length")
                if expected:
                    try:
                        expected_size = int(expected)
                    except ValueError:
                        expected_size = None
                downloaded = 0
                async with aiofiles.open(file_path, "wb") as file:
                    async for chunk in response.content.iter_chunked(64 * 1024):
                        await file.write(chunk)
                        downloaded += len(chunk)
                if expected_size is not None and downloaded != expected_size:
                    return (
                        False,
                        f"文件不完整：期望 {expected_size} 字节，实际 {downloaded} 字节",
                    )
                if downloaded == 0:
                    return False, "返回内容为空"
                return True, ""
        except Exception as e:
            return False, f"{type(e).__name__}: {e}"

    async def close(self):
        """Close the default HTTP session if it was created."""
        if self._owns_session and self.session and not self.session.closed:
            await self.session.close()

    def _get_session(self) -> aiohttp.ClientSession:
        """Create the default session on demand.

        Returns:
            The adapter's configured session or a lazily created default session.
        """
        if self.session is None:
            self.session = aiohttp.ClientSession()
            self._owns_session = True
        return self.session

    # ---------- 内部 HTTP 方法 ----------

    async def _request(
        self,
        url: str,
        *,
        method: str = "GET",
        data: dict | None = None,
        headers: dict | None = None,
        cookies: dict | None = None,
        ssl: bool = True,
        timeout: float = 20,
    ):
        headers = headers or self.HEADERS
        proxy = self.platform_cfg.proxy or None
        session = self._get_session()
        request_timeout = aiohttp.ClientTimeout(total=timeout)

        if method.upper() == "POST":
            async with session.post(
                url,
                data=data,
                headers=headers,
                cookies=cookies,
                ssl=ssl,
                proxy=proxy or None,
                timeout=request_timeout,
            ) as resp:
                return await self._parse_response(resp)

        async with session.get(
            url,
            headers=headers,
            cookies=cookies,
            ssl=ssl,
            proxy=proxy or None,
            timeout=request_timeout,
        ) as resp:
            return await self._parse_response(resp)

    async def _parse_response(self, resp: aiohttp.ClientResponse):
        try:
            resp_text = await resp.text()

            if resp.status != 200:
                logger.warning(f"HTTP 请求返回 {resp.status}: {resp_text[:200]}")
                return None

            if not resp_text.strip():
                logger.warning("HTTP 响应为空")
                return None

            try:
                return json.loads(resp_text)
            except json.JSONDecodeError:
                return resp_text

        except Exception as e:
            logger.warning(f"解析响应失败: {e}")
            return None
