from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import re
import socket
import time
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any, ClassVar
from urllib.parse import quote, urlencode, urljoin, urlparse, urlsplit

import aiohttp
from astrbot.api import logger

from ..fallback_plan import build_fallback_plan, canonical_builtin_id, parse_strategy
from ..lx_channels import (
    RESOLVERS,
    ChannelContext,
    ChannelHealth,
    channels_for,
    profile_qualities,
)
from ..lx_runtime import LxRuntimeRunner, is_public_http_url
from ..lx_script import (
    looks_like_script,
    parse_script_metadata,
    runtime_profile_from_script,
)
from ..lx_sources import LxSourceStore
from ..model import Platform, Song
from ..quality import (
    LX_QUALITY_CHOICES,
    QUALITY_ORDER as FULL_QUALITY_ORDER,
    build_quality_chain,
    normalize_quality,
    parse_fallback_mode,
    quality_rank,
)
from .base import BaseMusicPlayer


class _CandidateCursor:
    """按平台惰性取候选歌曲，扫过的候选留待后续复用。

    ``_playback_candidates`` 是惰性生成器：原曲能解析时不应触发任何跨平台
    搜索。回退计划按平台逐条推进，这里用游标只把生成器推进到需要的那个
    平台，取过的候选缓存起来，同一平台不再重复消费。
    """

    def __init__(self, source: AsyncIterator[tuple[Song, dict[str, str]]]):
        self._source = source
        self._pending: list[tuple[Song, dict[str, str]]] = []
        self._taken: dict[str, tuple[Song, dict[str, str]]] = {}
        self._done = False

    async def get(self, platform: str) -> tuple[Song, dict[str, str]] | None:
        """返回该平台的候选（歌曲 + 解析参数），没有候选时返回 None。"""
        cached = self._taken.get(platform)
        if cached is not None:
            return cached
        for entry in self._pending:
            if entry[1].get("platform") == platform:
                self._taken[platform] = entry
                return entry
        while not self._done:
            try:
                entry = await self._source.__anext__()
            except StopAsyncIteration:
                self._done = True
                break
            if entry[1].get("platform") == platform:
                self._taken[platform] = entry
                return entry
            self._pending.append(entry)
        return None

    async def aclose(self) -> None:
        """释放未消费完的候选生成器，避免协程泄漏告警。"""
        try:
            await self._source.aclose()
        except Exception:  # noqa: BLE001 - 关闭失败不影响结果
            pass


class _ScriptSwitcher:
    """按需进入/退出某个内置脚本的解析上下文，连续同一脚本不重复切换。"""

    def __init__(self, player: "LxMusic"):
        self._player = player
        self._active: str | None = None
        self._context = None

    async def use(self, script_id: str) -> None:
        """切换到指定脚本；空串表示沿用当前已加载音源。"""
        if self._active == script_id:
            return
        await self.close()
        if script_id:
            logger.info(f"LX 跨脚本回退：{script_id} 解析网关")
        self._context = self._player._script_context(script_id)
        await self._context.__aenter__()
        self._active = script_id

    async def close(self) -> None:
        """退出当前脚本上下文，恢复调用前的订阅配置。"""
        if self._context is None:
            return
        context, self._context = self._context, None
        self._active = None
        await context.__aexit__(None, None, None)


class LxMusic(BaseMusicPlayer):
    """LX-style music source adapter.

    LX sources such as HYWmusic expose only a ``musicUrl`` action: search is
    performed by the LX client's own platform APIs. This adapter mirrors that
    split by reusing the plugin's existing source adapters for search and
    sending the resulting platform identifiers to an LX-compatible HTTP
    service for high-quality playback and lyrics.
    """

    platform: ClassVar[Platform] = Platform(
        name="lx",
        display_name="内置音源",
    )
    supported_audio_qualities: ClassVar[tuple[str, ...]] = tuple(
        reversed(LX_QUALITY_CHOICES)
    )

    DEFAULT_API_BASE = "https://23.254.145.153"
    DEFAULT_CARD_KEY = "6C1F-53W0-GRKI-EVFG"
    DEFAULT_SUB_SOURCE = "auto"
    SUBSCRIPTION_TTL_SECONDS = 6 * 60 * 60
    STATIC_TTL_SECONDS = 60
    RUNTIME_SCRIPT_TTL_SECONDS = 6 * 60 * 60
    RUNTIME_SCRIPT_MAX_BYTES = 2 * 1024 * 1024
    CROSS_CACHE_TTL = 5 * 60
    MAX_RESOLVE_ATTEMPTS = 32
    """一次点歌最多解析多少次；跨脚本列表较长时也不会无限重试。"""

    QUALITY_ORDER: ClassVar[tuple[str, ...]] = FULL_QUALITY_ORDER

    API_BASE_RE = re.compile(
        r"""(?:const|let|var)?\s*[A-Z0-9_]*API(?:_BASE)?\s*=\s*['"](https?://[^'"]+)['"]""",
        re.IGNORECASE,
    )
    API_SERVERS_RE = re.compile(
        r"""[A-Z0-9_]*API_SERVERS\s*=\s*(?:JSON\.parse\(\s*)?(['"])(\[.*?\])\1""",
        re.IGNORECASE | re.DOTALL,
    )
    API_URL_RE = re.compile(
        r"""[A-Z0-9_]*API_URL\s*=\s*['"](https?://[^'"]+)['"]""",
        re.IGNORECASE,
    )
    API_KEY_RE = re.compile(
        r"""[A-Z0-9_]*API_KEY\s*=\s*['"]([^'"]+)['"]""",
        re.IGNORECASE,
    )
    HUIBQ_PROTOCOL_RE = re.compile(r"X-Request-Key|/url/\$\{", re.IGNORECASE)
    CARD_KEY_RE = re.compile(
        r"""[A-Z0-9_]*CARD_KEY\s*=\s*['"]([^'"]+)['"]""",
        re.IGNORECASE,
    )
    MUSIC_QUALITY_RE = re.compile(
        r"""MUSIC_QUALITY\s*=\s*(?:JSON\.parse\(\s*)?(['"])(\{.*?\})\1""",
        re.IGNORECASE | re.DOTALL,
    )

    # LX platform ID -> plugin adapters used for search.
    SOURCE_BACKENDS: ClassVar[dict[str, tuple[str, ...]]] = {
        "wy": ("netease",),
        "tx": ("qqmusic",),
        "kg": ("kugou",),
        "kw": ("kuwo",),
        "qs": (),
        "mg": (),
    }
    SOURCE_ORDER: ClassVar[tuple[str, ...]] = ("wy", "tx", "kg", "kw", "qs", "mg")
    CARD_TYPES: ClassVar[dict[str, str]] = {
        "wy": "163",
        "tx": "qq",
        "kg": "kugou",
        "kw": "kuwo",
        "qs": "qq",
        "mg": "qq",
    }
    # 栖弦脚本 sourceConfig 声明的最新音质上限（低 -> 高）
    QUALITY_LIMITS: ClassVar[dict[str, tuple[str, ...]]] = {
        "wy": (
            "128k", "320k", "flac", "flac24bit", "hires", "jyeffect",
            "sky", "atmos", "atmos_plus", "master", "jymaster",
        ),
        "tx": (
            "128k", "320k", "flac", "flac24bit", "hires", "atmos",
            "atmos_plus", "jyeffect", "sky", "master", "jymaster",
        ),
        "kg": (
            "128k", "320k", "flac", "flac24bit", "hires", "atmos",
            "master", "jymaster",
        ),
        "kw": (
            "128k", "320k", "flac", "flac24bit", "hires", "atmos",
            "atmos_plus", "master",
        ),
        "mg": (
            "128k", "320k", "flac", "flac24bit", "hires", "master",
            "atmos", "atmos_plus",
        ),
        "qs": ("128k", "320k", "flac"),
    }
    GD_SOURCE_MAP: ClassVar[dict[str, str]] = {
        "wy": "netease",
        "tx": "qqmusic",
        "kw": "kuwo",
        "kg": "kugou",
        "mg": "migu",
    }

    # ---------- adapter API ----------

    def __init__(self, config):
        """Initialize the adapter with empty subscription and cross-source caches."""
        super().__init__(config)
        self._subscription: dict | None = None
        self._subscription_checked_at = 0.0
        self._cross_cache: dict[str, tuple[float, list[Song]]] = {}
        self._channel_health = ChannelHealth()
        self._forced_retry_at = 0.0
        self._active_platform_order: list[str] | None = None
        self._script_depth = 0
        self._builtin_cache: dict[str, dict] = {}
        self._runtime = LxRuntimeRunner()
        self._runtime_script_cache: dict[str, tuple[float, str]] = {}
        self._runtime_dns_cache: dict[tuple[str, int], tuple[float, bool]] = {}
        self._runtime_headers: dict[str, dict[str, str]] = {}
        self._zddyr_token = ""
        self._zddyr_token_at = 0.0

    async def fetch_songs(
        self, keyword: str, limit: int, extra: str | None = None
    ) -> list[Song]:
        """Search through LX-compatible platform adapters.

        Args:
            keyword: Song or artist search text.
            limit: Maximum number of songs to return.
            extra: LX sub-source such as ``wy`` or ``tx``; ``auto`` tries all.

        Returns:
            Normalized songs carrying the identifiers required by the LX service.
        """
        keyword = keyword.strip()
        if not keyword or limit <= 0:
            return []

        subscription = await self._ensure_subscription()
        requested = (extra or self.platform_cfg.default_sub_source or self.DEFAULT_SUB_SOURCE).strip().lower()
        if requested in ("", "auto"):
            subscribed = subscription.get("platforms", ()) if subscription else ()
            sources = tuple(
                source for source in subscribed if source in self.SOURCE_BACKENDS
            ) or self.SOURCE_ORDER
        else:
            sources = (requested,)
        sources = tuple(source for source in sources if source in self.SOURCE_BACKENDS)
        if not sources:
            logger.warning(f"Unsupported LX sub-source: {requested!r}")
            return []

        if requested in ("", "auto"):
            results = await asyncio.gather(
                *(self._search_sub_source(keyword, limit, source) for source in sources),
                return_exceptions=True,
            )
            songs: list[Song] = []
            for result in results:
                if isinstance(result, list):
                    songs.extend(result)
                elif isinstance(result, Exception):
                    logger.debug(f"LX parallel search failed: {result}")
            return self._rank_songs(keyword, self._dedupe_songs(songs))[:limit]

        return await self._search_sub_source(keyword, limit, sources[0])

    async def fetch_extra(self, song: Song) -> Song:
        """Resolve a direct playback URL through the LX service.

        Args:
            song: LX song returned by search.

        Returns:
            The song with a refreshed audio URL when resolution succeeds. When
            every source fails, the song is returned unchanged so the caller can
            fall through to a file/text send mode instead of receiving a
            truncated preview clip.
        """
        if song.audio_url:
            return song
        await self._ensure_subscription()
        if not self._song_params(song):
            return song

        platform_order, script_order, platform_sources = self._fallback_settings()
        resolved = None
        for script_id in self._ordered_scripts(script_order, platform_sources):
            if script_id and not self._use_script_available(script_id):
                continue
            async with self._script_context(script_id):
                self._active_platform_order = platform_order
                resolved = await self._resolve_any(song)
            if resolved is not None:
                if script_id:
                    logger.info(f"LX 跨脚本解析成功（{script_id}）：{song.name}")
                break
        if resolved is None:
            logger.warning(
                f"LX 所有音源均无法解析播放地址：{song.name} - {song.artists}"
            )
            return song

        payload, quality, target = resolved
        if target is not None:
            logger.info(
                f"LX 改用 {target} 音源解析：{song.name} - {song.artists}"
            )
        song.audio_url = payload
        song.quality = quality
        return song

    async def download_audio(
        self, song: Song, quality: str | None = None
    ) -> Path | None:
        """Download audio through the strategy-driven fallback plan.

        流程由 :func:`core.fallback_plan.build_fallback_plan` 生成：
        先按音质从高到低解析当前平台，当前平台全部音质失败后换下一个平台；
        平台按 ``platform_order`` 自定义顺序，脚本按 ``script_order`` 严格顺序；
        原平台全不可播时再跨平台搜索同名歌曲（findMusic 兜底）。

        ``fallback_strategy`` 决定「降音质」与「跨脚本」谁优先：
        同脚本先降级，还是跨脚本保高音质。

        Args:
            song: Song whose audio should be downloaded.
            quality: Requested quality; voice messages pass ``standard``.

        Returns:
            Path to a verified complete audio file, or None.
        """
        await self._ensure_subscription()
        requested = self._normalize_quality(quality)
        budget = self.MAX_RESOLVE_ATTEMPTS

        # fetch_extra 已解析出的链接先直接复用，省一次往返；校验不过再走兜底链。
        # 仅当请求音质不低于已解析音质时才复用；语音条等低音质请求例外——
        # 复用 flac 链接意味着把整首无损下下来再转码，白下几十兆，先按低音质
        # 重新解析（省 70% 以上下载量），全部失败再用已解析链接兜底。
        reuse_skipped = False
        if song.audio_url:
            resolved_quality = self._normalize_quality(song.quality or requested)
            if self._quality_at_least(requested, resolved_quality):
                path = await super().download_audio(song, requested)
                if path:
                    return path
            else:
                reuse_skipped = True

        platform_order, script_order, platform_sources = self._fallback_settings()
        strategy = self._fallback_strategy()
        scripts = self._ordered_scripts(script_order, platform_sources)
        origin = str((song.source_params or {}).get("platform") or "")
        current_script = canonical_builtin_id(
            getattr(self.platform_cfg, "builtin_source", "") or ""
        )
        self._active_platform_order = platform_order

        plans = build_fallback_plan(
            qualities=self._plan_qualities(requested),
            platforms=platform_order,
            scripts=scripts,
            platform_sources=platform_sources,
            origin_platform=origin,
            current_script=current_script,
            strategy=strategy,
        )
        if not plans:
            logger.warning(f"LX 没有可用的回退计划：{song.name} - {song.artists}")
            return None

        cursor = _CandidateCursor(self._playback_candidates(song))
        switcher = _ScriptSwitcher(self)
        try:
            for plan in plans:
                if budget <= 0:
                    logger.warning("LX 解析次数已达上限，停止继续回退")
                    break
                entry = await cursor.get(plan.platform)
                if entry is None:
                    continue
                await switcher.use(plan.script)
                # 音质档位按当前脚本声明的上限过滤（换脚本后允许的档位会变）
                if plan.quality not in self._quality_chain(plan.platform, requested):
                    continue
                target, params = entry
                budget -= 1
                payload = await self._safe_resolve(target, params, plan.quality)
                if not payload:
                    continue
                # 下载前还会再校验一次真实时长，试听片段会被拒绝并继续下一个组合
                path = await super().download_audio(
                    replace(target, audio_url=payload, quality=plan.quality),
                    plan.quality,
                )
                if not path:
                    logger.info(
                        f"LX {plan.platform}/{plan.quality} 文件不可用，继续降级"
                    )
                    continue
                logger.info(
                    f"LX 回退成功（脚本 {plan.script or '当前'}/{plan.platform}/"
                    f"{plan.quality} / 策略 {strategy}）：{song.name} - {song.artists}"
                )
                song.audio_url = payload
                song.quality = plan.quality
                return path
        finally:
            await switcher.close()
            await cursor.aclose()

        logger.warning(f"LX 所有音源均无法获取完整音频：{song.name} - {song.artists}")

        # 低音质重解析全部失败：退回已解析的高音质链接兜底，多下点流量总比失败强
        if reuse_skipped and song.audio_url:
            logger.info(f"LX 低音质解析失败，复用已解析链接兜底：{song.name}")
            return await super().download_audio(song, requested)
        return None

    def _normalize_quality(self, quality: str | None) -> str:
        """Map caller-facing quality names to LX quality identifiers."""
        raw = (quality or self.platform_cfg.quality or "flac").strip()
        return normalize_quality(raw) or "flac"

    @staticmethod
    def _quality_at_least(actual: str, required: str) -> bool:
        """Whether ``actual`` quality is at least as good as ``required``."""
        return quality_rank(normalize_quality(actual)) >= quality_rank(
            normalize_quality(required)
        )

    def _quality_fallback_mode(self) -> str:
        """读取音质降级方式（step_by_step / direct_128k / off）。"""
        settings = getattr(self.cfg, "lx_settings", None)
        return parse_fallback_mode(
            getattr(settings, "quality_fallback_mode", None)
            or getattr(self.platform_cfg, "quality_fallback_mode", None)
        )

    async def _resolve_any(
        self, song: Song, *, platform_order: list[str] | None = None
    ) -> tuple[str, str, str | None] | None:
        """Walk every candidate at every quality until one URL resolves.

        Returns:
            ``(播放地址, 音质, 实际使用的平台)``，全部失败时返回 None。
        """
        budget = self.MAX_RESOLVE_ATTEMPTS
        if platform_order is not None:
            self._active_platform_order = platform_order
        async for target, params in self._playback_candidates(song):
            if budget <= 0:
                break
            budget -= 1
            resolved = await self._resolve_best_quality(target, params)
            if resolved is None:
                continue
            payload, quality = resolved
            sub_source = params.get("platform", "")
            original = (song.source_params or {}).get("platform")
            return payload, quality, None if sub_source == original else sub_source
        return None

    async def _resolve_best_quality(
        self, song: Song, params: dict[str, str], preferred: str | None = None
    ) -> tuple[str, str] | None:
        """Try the requested quality first, then fall back to lower ones.

        LX 服务在拿不到指定音质时会直接报「所有音源均获取失败」（HTTP 500），
        所以必须自己降级重试，否则无损解析失败就等于整首歌都拿不到。

        Args:
            song: 待解析的歌曲，用于补充时长等校验参数。
            params: LX 平台标识参数。
            preferred: 优先尝试的音质，缺省按配置推断。

        Returns:
            ``(播放地址, 实际音质)``，全部失败时返回 None。
        """
        sub_source = params.get("platform", "")
        chain = self._quality_chain(sub_source, preferred)
        for quality in chain:
            payload = await self._safe_resolve(song, params, quality)
            if payload:
                if quality != chain[0]:
                    logger.info(f"LX 已降级到 {quality} 解析：{song.name}")
                return payload, quality
        logger.debug(f"LX {sub_source} 全部音质均解析失败：{'/'.join(chain)}")
        return None

    async def _safe_resolve(
        self, song: Song, params: dict[str, str], quality: str
    ) -> str | None:
        """解析单次播放地址，网络异常不打断整个回退链。"""
        try:
            payload = await self._resolve_audio_url(song, params, quality)
        except Exception as exc:
            logger.debug(
                f"LX 解析 {params.get('platform')}/{quality} 异常：{exc}"
            )
            return None
        if not payload:
            logger.debug(
                f"LX 解析 {params.get('platform')}/{quality} 未返回地址"
            )
        return payload

    def _quality_chain(
        self, sub_source: str, preferred: str | None = None
    ) -> list[str]:
        """Build a descending quality list starting at the preferred value.

        只在音源声明的档位里选择，并保证不会高于请求音质（不升档）。
        """
        subscribed = (self._subscription or {}).get("qualities") or {}
        allowed = (
            subscribed.get(sub_source)
            or self.QUALITY_LIMITS.get(sub_source, self.supported_audio_qualities)
        )
        head = preferred if preferred is not None else getattr(self.platform_cfg, "quality", None)
        return build_quality_chain(
            self._normalize_quality(head), allowed, self._quality_fallback_mode()
        )

    async def _resolve_audio_url(
        self, song: Song, params: dict[str, str], quality: str
    ) -> str | None:
        """Resolve one playback URL by walking the active source's channels.

        内置音源不再绑死单一网关：profile 声明一组解析通道（GD、海棠、溯音等），
        按顺序尝试；通道连续失败会进入冷却期自动跳过，探测成功的通道优先。
        """
        await self._ensure_subscription()
        platform = params.get("platform", "")
        source = self._subscription or {}
        channels = [str(item).strip().lower() for item in source.get("channels") or ["toside"]]
        ids = dict(self._song_params(song) or params)
        if song.duration:
            ids.setdefault("duration", str(song.duration // 1000))

        async def run_lx_runtime(
            runtime_platform: str,
            runtime_quality: str,
            runtime_ids: dict[str, Any],
            music_info: dict[str, Any],
        ) -> str | None:
            profile = self._subscription or {}
            if str(profile.get("runtime") or "").strip().lower() != "node":
                return None
            script = await self._runtime_script(profile)
            if not script:
                return None
            resolve_ex = getattr(self._runtime, "resolve_ex", None)
            if callable(resolve_ex):
                result = await resolve_ex(
                    script,
                    source=runtime_platform,
                    quality=runtime_quality,
                    music_info=music_info,
                    request_handler=self._runtime_http_request,
                )
                if not isinstance(result, dict):
                    return None
                url = str(result.get("url") or "")
                if not url:
                    return None
                self._remember_runtime_headers(url, result.get("headers"))
                return url
            return await self._runtime.resolve(
                script,
                source=runtime_platform,
                quality=runtime_quality,
                music_info=music_info,
                request_handler=self._runtime_http_request,
            )

        ctx = ChannelContext(
            request=self._request,
            api_base=self._api_base(),
            card_key=self._card_key(),
            keyword=self._search_keyword(song),
            timeout=12.0,
            zddyr_token=self._zddyr_token,
            zddyr_token_at=self._zddyr_token_at,
            runtime=run_lx_runtime,
            runtime_music_info=self._runtime_music_info(song, platform, quality, ids),
        )

        def remember_token():
            self._zddyr_token = ctx.zddyr_token
            self._zddyr_token_at = ctx.zddyr_token_at

        candidates = channels_for(platform, quality, channels)
        # 还有可用通道时严格跳过冷却中的坏通道；只有全部都在冷却时，
        # 最多每 60 秒强制真试一次首个冷却通道——上游恢复后不必干等满
        # 10 分钟冷却，也避免每次点歌都被坏通道拖慢。
        any_usable = any(self._channel_health.usable(name) for name in candidates)
        force_allowed = (
            not any_usable and time.time() - self._forced_retry_at >= 60
        )
        tried = 0
        forced = False
        for name in candidates:
            if not self._channel_health.usable(name):
                if not force_allowed or forced or tried:
                    logger.debug(f"LX 通道 {name} 冷却中，跳过")
                    continue
                forced = True
                self._forced_retry_at = time.time()
                logger.info(f"LX 所有通道冷却中，强制重试 {name}（{platform}/{quality}）")
            tried += 1
            resolver = RESOLVERS.get(name)
            if resolver is None:
                continue
            try:
                payload = await resolver(ctx, platform, quality, ids)
            except Exception as exc:
                self._channel_health.record_failure(name)
                logger.debug(f"LX 通道 {name} 异常：{exc}")
                continue
            remember_token()
            if payload:
                # 拿到地址不等于能播：先拉前 2 KB 校验状态码与音频头，
                # 403/404/版权限制/错误页当场判失败，继续走下一个通道，
                # 免得把死链交给下载层白等一轮超时。
                playable, reason = await self.probe_audio_url(payload)
                if not playable:
                    self._channel_health.record_failure(name)
                    logger.info(
                        f"LX 通道 {name} 返回不可播放地址（{reason}），继续换源"
                        f"（{platform}/{quality}）"
                    )
                    continue
                self._channel_health.record_success(name)
                return payload
            # 静默无链接也算失败：连续两次才进冷却，偶发歌曲不支持不会误伤
            self._channel_health.record_failure(name)
            logger.debug(f"LX 通道 {name} 未返回地址（{platform}/{quality}）")
        remember_token()
        return None

    def _remember_runtime_headers(self, url: str, headers: Any) -> None:
        """Keep sanitized playback headers returned by an LX script for this URL."""
        if not isinstance(headers, dict) or not headers:
            return
        cleaned: dict[str, str] = {}
        for key, value in headers.items():
            name = str(key or "").strip()
            text = str(value if value is not None else "").strip()
            if (
                not name
                or len(name) > 128
                or len(text) > 8192
                or "\r" in name
                or "\n" in name
                or "\r" in text
                or "\n" in text
            ):
                continue
            cleaned[name] = text
        if not cleaned:
            return
        if len(self._runtime_headers) >= 256:
            self._runtime_headers.clear()
        self._runtime_headers[url] = cleaned

    def _download_headers(self, url: str) -> dict[str, str]:
        """Merge script-provided playback headers with the base CDN headers."""
        headers = super()._download_headers(url)
        extra = self._runtime_headers.get(url) if isinstance(self._runtime_headers, dict) else None
        if isinstance(extra, dict):
            blocked = {
                "host",
                "content-length",
                "connection",
                "transfer-encoding",
                "proxy-authorization",
                "proxy-connection",
                "range",
            }
            for key, value in extra.items():
                if str(key).lower() not in blocked:
                    headers[str(key)] = str(value)
        return headers

    async def close(self) -> None:
        """Release cached runtime playback headers, sandboxes and base resources."""
        if isinstance(self._runtime_headers, dict):
            self._runtime_headers.clear()
        runtime = getattr(self, "_runtime", None)
        closer = getattr(runtime, "close", None)
        if callable(closer):
            try:
                await closer()
            except Exception as exc:  # noqa: BLE001 - 退出清理失败不影响主流程
                logger.debug(f"LX 运行时关闭失败：{exc}")
        await super().close()

    def _runtime_music_info(
        self, song: Song, platform: str, quality: str, ids: dict[str, Any]
    ) -> dict[str, Any]:
        """Build the LX ``musicInfo`` object expected by community scripts."""
        identifiers = {
            str(key): value
            for key, value in ids.items()
            if value not in (None, "") and isinstance(value, (str, int, float, bool))
        }
        preferred_id = {
            "wy": identifiers.get("songId") or identifiers.get("songmid"),
            "tx": identifiers.get("songmid") or identifiers.get("songId"),
            "kg": identifiers.get("hash") or identifiers.get("songId"),
            "kw": identifiers.get("rid") or identifiers.get("songId"),
            "mg": identifiers.get("copyrightId") or identifiers.get("songId"),
        }.get(platform) or song.id
        songmid = identifiers.get("songmid") or (
            preferred_id if platform in ("wy", "tx") else ""
        )
        declared = (self._subscription or {}).get("qualities") or {}
        qualities = list(declared.get(platform) or self.QUALITY_LIMITS.get(platform, ()))
        if quality and quality not in qualities:
            qualities.insert(0, quality)
        qualities = list(dict.fromkeys(str(item) for item in qualities if item))
        type_map = {item: {"size": ""} for item in qualities}
        info: dict[str, Any] = {
            **identifiers,
            "title": song.name or "",
            "name": song.name or "",
            "artist": song.artists or "",
            "singer": song.artists or "",
            "source": platform,
            "type": quality,
            "types": [{"type": item, "size": ""} for item in qualities],
            "_types": type_map,
        }
        # 部分脚本（如 QQ 音乐子源）会额外读取这些字段，存在才写入
        for key in (
            "strMediaMid",
            "trackId",
            "track_id",
            "musicrid",
            "albumId",
            "albumMid",
            "bvid",
            "aid",
            "sid",
        ):
            value = identifiers.get(key)
            if value not in (None, "") and key not in info:
                info[key] = value
        # LX 脚本常用 `musicInfo.hash ?? musicInfo.songmid ?? musicInfo.id`
        # 取歌曲 ID；空字符串不是 nullish，`??` 会命中它并误判为「无歌曲ID」。
        # 因此只写入真正有值的标识字段，让脚本自然回退到下一个可用 ID。
        id_fields = {
            "id": preferred_id,
            "songId": identifiers.get("songId") or preferred_id,
            "songmid": songmid,
            "mid": songmid,
            "hash": identifiers.get("hash"),
            "copyrightId": identifiers.get("copyrightId"),
        }
        for key, value in id_fields.items():
            text = str(value or "").strip()
            if text:
                info[key] = text
        album = str(identifiers.get("albumName") or "").strip()
        if album:
            info["albumName"] = album
        if song.duration:
            info["duration"] = max(0, int(song.duration // 1000))
        return info

    async def _runtime_script(self, profile: dict[str, Any]) -> str | None:
        """Read a bundled LX script, or safely download it if the bundle is absent."""
        cache_key = str(
            profile.get("id") or profile.get("file") or profile.get("script_url") or ""
        )
        if not cache_key:
            return None
        now = time.time()
        cached = self._runtime_script_cache.get(cache_key)
        if cached and now - cached[0] < self.RUNTIME_SCRIPT_TTL_SECONDS:
            return cached[1]

        script: str | None = None
        local_id = str(profile.get("local_id") or "").strip()
        if local_id:
            store = self._source_store()
            if store is not None:
                script = store.read_script(local_id)
            if script is None:
                logger.warning(f"LX 本地脚本缺失：{local_id}")
                return None
            if len(script.encode("utf-8")) > self.RUNTIME_SCRIPT_MAX_BYTES:
                logger.warning(f"LX 本地脚本超过 2 MB：{local_id}")
                return None
        builtin_dir = Path(__file__).resolve().parents[2] / "builtin_lx"
        filename = str(profile.get("file") or "").strip()
        if script is None and filename:
            candidate = (builtin_dir / filename).resolve()
            if candidate.parent == builtin_dir.resolve() and candidate.is_file():
                try:
                    raw = candidate.read_bytes()
                    if len(raw) <= self.RUNTIME_SCRIPT_MAX_BYTES:
                        script = raw.decode("utf-8-sig")
                    else:
                        logger.warning(f"LX 内置脚本超过 2 MB：{candidate.name}")
                        return None
                except (OSError, UnicodeDecodeError) as exc:
                    logger.warning(f"LX 内置脚本读取失败：{type(exc).__name__}: {exc}")
                    return None

        if script is None:
            script_url = str(profile.get("script_url") or "").strip()
            if not script_url:
                logger.warning(f"LX 运行时脚本缺失：{cache_key}")
                return None
            try:
                response = await self._runtime_http_request(
                    script_url,
                    {
                        "headers": {
                            "Accept": "text/javascript,application/javascript,*/*",
                            "User-Agent": "lx-music-request/1.0.0",
                        },
                        "timeout": 12,
                    },
                )
                if not 200 <= int(response.get("statusCode") or 0) < 300:
                    raise ValueError(f"脚本服务器返回 HTTP {response.get('statusCode')}")
                script = str(response.get("body") or "")
                if not script.strip() or re.match(
                    r"\s*(?:<!doctype\s+html|<html\b|<head\b|<body\b)",
                    script,
                    re.IGNORECASE,
                ):
                    raise ValueError("下载内容为空或不是 JavaScript")
                if len(script.encode("utf-8")) > self.RUNTIME_SCRIPT_MAX_BYTES:
                    raise ValueError("脚本超过 2 MB")
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - no source URL should break playback
                logger.warning(f"LX 运行时脚本下载失败：{type(exc).__name__}: {exc}")
                return None

        self._runtime_script_cache[cache_key] = (now, script)
        return script

    async def _validate_runtime_url(self, url: str) -> None:
        """Validate URL syntax and reject DNS names resolving to non-public IPs."""
        from ..lx_runtime import is_public_http_url

        if not is_public_http_url(url):
            raise ValueError("请求地址无效或指向本机/内网")
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
            key = (host.lower(), port)
            cached = self._runtime_dns_cache.get(key)
            now = time.monotonic()
            if cached and cached[0] > now:
                if not cached[1]:
                    raise ValueError("请求域名解析到本机或非公网地址")
                return
            records = await asyncio.get_running_loop().getaddrinfo(
                host, port, type=socket.SOCK_STREAM
            )
            addresses = {ipaddress.ip_address(item[4][0]) for item in records}
            is_public = bool(addresses) and all(item.is_global for item in addresses)
            self._runtime_dns_cache[key] = (now + 30.0, is_public)
            if len(self._runtime_dns_cache) > 256:
                self._runtime_dns_cache = {
                    dns_key: entry
                    for dns_key, entry in self._runtime_dns_cache.items()
                    if entry[0] > now
                }
            if not is_public:
                raise ValueError("请求域名解析到本机或非公网地址")
        else:
            if not address.is_global:
                raise ValueError("请求地址指向本机或非公网地址")

    async def _runtime_http_request(
        self, url: str, options: dict[str, Any]
    ) -> dict[str, Any]:
        """Perform one bounded HTTP request on behalf of an LX JavaScript source."""
        method = str(options.get("method") or "GET").upper()
        if method not in {"GET", "POST", "HEAD"}:
            raise ValueError("LX 运行时只允许 GET、POST、HEAD 请求")
        headers_raw = options.get("headers")
        if headers_raw is not None and not isinstance(headers_raw, dict):
            raise ValueError("请求头格式无效")
        headers: dict[str, str] = {}
        blocked_headers = {
            "host",
            "content-length",
            "connection",
            "transfer-encoding",
            "proxy-authorization",
            "proxy-connection",
        }
        for key, value in (headers_raw or {}).items():
            name = str(key).strip()
            text = str(value)
            if (
                not name
                or len(name) > 128
                or len(text) > 8192
                or "\r" in name
                or "\n" in name
                or "\r" in text
                or "\n" in text
                or name.lower() in blocked_headers
            ):
                continue
            headers[name] = text
            if len(headers) >= 64:
                break

        body = options.get("body", options.get("data"))
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
        elif body is not None and not isinstance(body, str):
            body = str(body)
        if body is not None and len(body.encode("utf-8")) > 256 * 1024:
            raise ValueError("请求正文超过大小限制")
        timeout_value = options.get("timeout", options.get("timeoutMs", 12))
        try:
            timeout_seconds = float(timeout_value)
        except (TypeError, ValueError):
            timeout_seconds = 12.0
        if timeout_seconds > 120:
            timeout_seconds /= 1000
        timeout_seconds = max(0.5, min(timeout_seconds, 18.0))
        request_timeout = aiohttp.ClientTimeout(total=timeout_seconds)
        proxy = getattr(self.platform_cfg, "proxy", None) or None
        session = self._get_session()
        current_url = url
        current_method = method
        current_body = body

        for redirect_count in range(6):
            await self._validate_runtime_url(current_url)
            async with session.request(
                current_method,
                current_url,
                data=current_body,
                headers=headers,
                proxy=proxy,
                timeout=request_timeout,
                allow_redirects=False,
            ) as response:
                if response.status in {301, 302, 303, 307, 308}:
                    location = response.headers.get("Location")
                    if not location:
                        return {
                            "statusCode": response.status,
                            "headers": dict(response.headers),
                            "body": "",
                        }
                    if redirect_count >= 5:
                        raise ValueError("LX 请求重定向次数超过限制")
                    current_url = urljoin(str(response.url), location)
                    if response.status in {301, 302, 303} and current_method != "HEAD":
                        current_method = "GET"
                        current_body = None
                    continue
                max_response_bytes = 2 * 1024 * 1024
                content_buffer = bytearray()
                while len(content_buffer) <= max_response_bytes:
                    chunk = await response.content.read(
                        min(64 * 1024, max_response_bytes + 1 - len(content_buffer))
                    )
                    if not chunk:
                        break
                    content_buffer.extend(chunk)
                if len(content_buffer) > max_response_bytes:
                    raise ValueError("LX 响应正文超过 2 MB")
                content = bytes(content_buffer)
                encoding = response.charset or "utf-8"
                try:
                    response_body = content.decode(encoding, errors="replace")
                except LookupError:
                    response_body = content.decode("utf-8", errors="replace")
                return {
                    "statusCode": int(response.status),
                    "headers": dict(response.headers),
                    "body": response_body,
                }
        raise ValueError("LX 请求重定向次数超过限制")

    async def _playback_candidates(
        self,
        song: Song,
        *,
        platform_order: list[str] | None = None,
        platform_sources: dict[str, str] | None = None,
    ) -> AsyncIterator[tuple[Song, dict[str, str]]]:
        """Yield the ordered fallback list lazily: original, other platforms, re-search.

        惰性生成：原曲能解析时不会触发任何跨平台搜索。跨平台顺序可用
        ``platform_order`` 自定义；``platform_sources`` 用于筛出各平台指定音源
        的候选（指定脚本在跨脚本轮生效，这里只影响候选排序）。

        Yields:
            ``(候选歌曲, LX 参数)``，已按平台与 ID 去重。
        """
        seen: set[tuple[str, str]] = set()

        def remember(candidate: Song) -> tuple[Song, dict[str, str]] | None:
            params = self._song_params(candidate)
            if not params:
                return None
            key = (params.get("platform", ""), candidate.id)
            if key in seen:
                return None
            seen.add(key)
            return candidate, params

        first = remember(song)
        if first:
            yield first

        order = platform_order or getattr(self, "_active_platform_order", None)
        keywords = [self._search_keyword(song), (song.name or "").strip()]
        for keyword in dict.fromkeys(k for k in keywords if k):
            # 每一轮：同名（同歌手）在其他平台重新搜索，然后重新走一遍音质降级
            for item in await self._cross_source_songs(
                song, keyword, platform_order=order
            ):
                entry = remember(item)
                if entry:
                    yield entry

    @staticmethod
    def _search_keyword(song: Song) -> str:
        """Build the search keyword used for cross-source fallback."""
        return " ".join(part for part in (song.name, song.artists) if part).strip()

    async def _cross_source_songs(
        self, song: Song, keyword: str, *, platform_order: list[str] | None = None
    ) -> list[Song]:
        """Search the same title on every other LX sub-source."""
        if not keyword:
            return []
        exclude = (song.source_params or {}).get("platform")
        order = platform_order or list(self.SOURCE_ORDER)

        cached = self._cross_cache.get(keyword)
        if cached and time.time() - cached[0] < self.CROSS_CACHE_TTL:
            found = cached[1]
        else:
            sources = [source for source in order if source != exclude]
            results = await asyncio.gather(
                *(self._search_sub_source(keyword, 3, source) for source in sources),
                return_exceptions=True,
            )
            found = []
            for result in results:
                if isinstance(result, Exception):
                    logger.debug(f"LX 跨平台搜索失败：{result}")
                    continue
                found.extend(
                    item for item in result if self._is_same_song(song, item)
                )
            self._cross_cache[keyword] = (time.time(), found)
            if len(self._cross_cache) > 64:
                self._cross_cache.pop(next(iter(self._cross_cache)))

        ranked = self._rank_songs(keyword, list(found))
        picked: dict[str, Song] = {}
        for item in ranked:
            sub_source = (item.source_params or {}).get("platform")
            if not sub_source or sub_source == exclude or sub_source in picked:
                continue
            picked[sub_source] = item
        # 自定义顺序时按 order 排列平台；每个平台内仍是匹配度最高的那首。
        result = list(picked.values())
        if platform_order:
            index = {name: i for i, name in enumerate(order)}
            result.sort(
                key=lambda s: index.get((s.source_params or {}).get("platform", ""), 999)
            )
        return result

    ARTIST_SPLIT_RE = re.compile(r"[/、,，&;；]|\bfeat\.?|\bft\.?|\bwith\b", re.I)

    def _artist_keys(self, value: str | None) -> set[str]:
        """Split an artist string into normalized names."""
        if not value:
            return set()
        parts = self.ARTIST_SPLIT_RE.split(value)
        return {key for key in (self._normalize_match_text(part) for part in parts) if key}

    def _title_key(self, song: Song) -> str:
        """Normalize a title, dropping artist names embedded in it."""
        name = (song.name or "").strip()
        for part in self.ARTIST_SPLIT_RE.split(song.artists or ""):
            artist = part.strip()
            if len(artist) >= 2 and artist in name:
                name = name.replace(artist, " ")
        return self._normalize_match_text(name)

    def _is_same_song(self, base: Song, other: Song) -> bool:
        """Check that a candidate really is the same track.

        歌名和歌手必须同时对上才允许用它兜底：宁可这首不放，也不放错歌。

        Args:
            base: 用户点的那首歌。
            other: 其他音源搜索出来的候选。

        Returns:
            是否视为同一首歌。
        """
        title = self._title_key(base)
        other_title = self._title_key(other)
        if not title or title != other_title:
            return False
        artists = self._artist_keys(base.artists)
        other_artists = self._artist_keys(other.artists)
        if not artists or not other_artists:
            # 缺少歌手信息就无法确认是同一首，直接放弃
            return False
        return bool(artists & other_artists)

    async def fetch_comments(self, song: Song) -> Song:
        """Delegate comment retrieval to the original source adapter.

        Args:
            song: LX song returned by search.

        Returns:
            The song with comments when the underlying source provides them.
        """
        params = self._song_params(song)
        backend = self._backend_for_params(params) if params else None
        if backend is None:
            return song
        try:
            return await backend.fetch_comments(song)
        except Exception as exc:
            logger.debug(f"LX comment lookup failed: {exc}")
            return song
        finally:
            await backend.close()

    async def fetch_lyrics(self, song: Song) -> Song:
        """Resolve lyrics through the LX service, with a source fallback.

        Args:
            song: LX song whose lyrics should be fetched.

        Returns:
            The song with lyrics when available.
        """
        if song.lyrics:
            return song
        await self._ensure_subscription()
        params = self._song_params(song)
        if not params:
            return song

        lyric = await self._fetch_direct_lyric(params)
        if not lyric:
            lyric = await self._fetch_service_lyric(params)
        if lyric:
            song.lyrics = lyric
            return song

        backend = self._backend_for_params(params)
        if backend is None:
            return song
        try:
            return await backend.fetch_lyrics(song)
        except Exception as exc:
            logger.debug(f"LX lyric fallback failed: {exc}")
            return song
        finally:
            await backend.close()

    # ---------- search ----------

    async def _search_sub_source(
        self, keyword: str, limit: int, sub_source: str
    ) -> list[Song]:
        """Search one LX sub-source through its plugin adapter."""
        if sub_source == "mg":
            found = await self._search_native_migu(keyword, limit)
            return [
                song
                for song in (
                    self._normalize_song(item, "migu", "mg") for item in found[:limit]
                )
                if song is not None
            ]

        for backend_name in self.SOURCE_BACKENDS[sub_source]:
            backend = self._backend(backend_name)
            if backend is None:
                continue
            try:
                found = await backend.fetch_songs(keyword, limit, extra=None)
            except Exception as exc:
                logger.warning(f"LX search via {backend_name} failed: {exc}")
                continue
            finally:
                await backend.close()

            songs = [
                self._normalize_song(song, backend_name, sub_source)
                for song in found[:limit]
                if song.id
            ]
            songs = [song for song in songs if song is not None]
            if songs:
                return songs
        return []

    async def _search_native_migu(self, keyword: str, limit: int) -> list[Song]:
        """Search Migu with the signed API used by LX Music desktop."""
        timestamp = str(int(time.time() * 1000))
        device_id = "963B7AA0D21511ED807EE5846EC87D20"
        signature = "6cdc72a439cef99a3418d2a78aa28c73"
        sign = hashlib.md5(
            f"{keyword}{signature}yyapp2d16148780a1dcc7408e06336b98cfd50"
            f"{device_id}{timestamp}".encode()
        ).hexdigest()
        query = urlencode(
            {
                "isCorrect": 0,
                "isCopyright": 1,
                "searchSwitch": '{"song":1,"album":0,"singer":0,"tagSong":1,"mvSong":0,"bestShow":1,"songlist":0,"lyricSong":0}',
                "pageSize": limit,
                "text": keyword,
                "pageNo": 1,
                "sort": 0,
                "sid": "USS",
            }
        )
        headers = {
            "uiVersion": "A_music_3.6.1",
            "deviceId": device_id,
            "timestamp": timestamp,
            "sign": sign,
            "channel": "0146921",
            "User-Agent": (
                "Mozilla/5.0 (Linux; U; Android 11.0.0; zh-cn; MI 11 "
                "Build/OPR1.170623.032) AppleWebKit/534.30 Mobile Safari/534.30"
            ),
        }
        try:
            result = await self._request(
                f"https://jadeite.migu.cn/music_search/v3/search/searchAll?{query}",
                headers=headers,
            )
        except Exception as exc:
            logger.warning(f"LX Migu search failed: {exc}")
            return []
        if not isinstance(result, dict) or result.get("code") != "000000":
            logger.warning("LX Migu search returned an invalid response")
            return []

        data = result.get("songResultData") or {}
        groups = data.get("resultList") or []
        songs: list[Song] = []
        seen: set[str] = set()
        for group in groups:
            if not isinstance(group, list):
                continue
            for item in group:
                if not isinstance(item, dict):
                    continue
                copyright_id = str(item.get("copyrightId") or "").strip()
                song_id = str(item.get("songId") or "").strip()
                if not copyright_id or not song_id or copyright_id in seen:
                    continue
                seen.add(copyright_id)

                singers = item.get("singerList") or []
                artists = "、".join(
                    str(singer.get("name"))
                    for singer in singers
                    if isinstance(singer, dict) and singer.get("name")
                )
                cover = item.get("img3") or item.get("img2") or item.get("img1") or ""
                if isinstance(cover, str) and cover and not cover.startswith(
                    ("http://", "https://")
                ):
                    cover = f"http://d.musicapp.migu.cn{cover}"
                duration = item.get("duration")
                songs.append(
                    Song(
                        id=song_id,
                        source="migu",
                        card_type="qq",
                        name=item.get("name"),
                        artists=artists or None,
                        duration=int(duration) * 1000 if duration else None,
                        cover_url=cover or None,
                        page_url=f"https://music.migu.cn/v3/music/song/{song_id}",
                        note=item.get("album"),
                        source_params={
                            "platform": "mg",
                            "songId": song_id,
                            "copyrightId": copyright_id,
                        },
                    )
                )
                if len(songs) >= limit:
                    return songs
        return songs

    def _dedupe_songs(self, songs: list[Song]) -> list[Song]:
        """Remove songs with the same source platform and identifier."""
        seen: set[tuple[str, str]] = set()
        result: list[Song] = []
        for song in songs:
            params = song.source_params or {}
            key = (str(params.get("platform") or song.source or ""), song.id)
            if key in seen:
                continue
            seen.add(key)
            result.append(song)
        return result

    @staticmethod
    def _normalize_match_text(value: str | None) -> str:
        """Normalize text for LX-style title and artist matching."""
        if not value:
            return ""
        return re.sub(
            r"[\s'\".,，。、&()（）\[\]【】《》〈〉「」『』~!?？:：;；|<>/\\-]+",
            "",
            value,
        ).casefold()

    def _rank_songs(self, keyword: str, songs: list[Song]) -> list[Song]:
        """Rank parallel search results by normalized title and artist match."""
        query = self._normalize_match_text(keyword)
        terms = [self._normalize_match_text(part) for part in keyword.split()]
        terms = [term for term in terms if term]

        def score(song: Song) -> int:
            name = self._normalize_match_text(song.name)
            artist = self._normalize_match_text(song.artists)
            points = 0
            if name and name == query:
                points += 100
            elif name and query and (query in name or name in query):
                points += 60
            if artist and query and (query in artist or artist in query):
                points += 40
            if any(name == term for term in terms):
                points += 30
            if any(artist == term for term in terms):
                points += 20
            return points

        return sorted(songs, key=score, reverse=True)

    def _normalize_song(
        self, song: Song, backend_name: str, sub_source: str
    ) -> Song | None:
        """Attach LX identifiers and route metadata to a backend song."""
        params = self._platform_params(song, backend_name, sub_source)
        if not params:
            return None
        params["platform"] = sub_source
        params["source"] = sub_source
        return Song(
            id=song.id,
            source=self.platform.name,
            card_type=self.CARD_TYPES.get(sub_source) or song.card_type,
            name=song.name,
            artists=song.artists,
            duration=song.duration,
            cover_url=song.cover_url,
            page_url=song.page_url,
            note=song.note,
            album_id=song.album_id,
            album_audio_id=song.album_audio_id,
            source_params=params,
        )

    def _platform_params(
        self, song: Song, backend_name: str, sub_source: str
    ) -> dict[str, str] | None:
        """Build the identifier fields expected by ``/api/music/url``."""
        params: dict[str, str] = {}
        if backend_name == "netease":
            params["songId"] = song.id
        elif backend_name == "qqmusic":
            song_mid = (song.note or "").strip()
            if not song_mid and song.page_url:
                song_mid = song.page_url.rstrip("/").rsplit("/", 1)[-1]
            params["songId"] = song.id
            if song_mid:
                params["songmid"] = song_mid
        elif backend_name == "kugou":
            params["hash"] = song.id
            params["songId"] = song.id
            if song.album_id:
                params["albumId"] = str(song.album_id)
            if song.album_audio_id:
                params["albumAudioId"] = str(song.album_audio_id)
            if song.note and song.note.isdigit():
                params["albumAudioId"] = params["albumAudioId"] if "albumAudioId" in params else song.note
        elif backend_name == "kuwo":
            params["rid"] = song.id
            params["songId"] = song.id
        elif backend_name == "migu":
            params["songId"] = song.id
            copyright_id = (song.source_params or {}).get("copyrightId")
            if copyright_id:
                params["copyrightId"] = str(copyright_id)
        else:
            return None
        return params

    def _song_params(self, song: Song) -> dict[str, str] | None:
        """Read LX identifiers from a song produced by this adapter."""
        params = song.source_params
        if not isinstance(params, dict) or not params.get("platform"):
            return None
        result = {key: str(value) for key, value in params.items() if value not in (None, "")}
        result["platform"] = str(result["platform"])
        result["source"] = result["platform"]
        return result

    # ---------- backend helpers ----------

    def _backend_class(self, name: str) -> type[BaseMusicPlayer] | None:
        """Find a registered source adapter by platform name."""
        return next(
            (
                cls
                for cls in BaseMusicPlayer.get_all_subclass()
                if cls.platform.name == name and cls is not LxMusic
            ),
            None,
        )

    def _backend(self, name: str) -> BaseMusicPlayer | None:
        """Instantiate a source adapter for searching.

        这里刻意不看平台的 enable 开关：那个开关只表示「用官方账号参与搜歌与
        音质回退」，默认关闭。内置音源要覆盖六个平台，必须能匿名借用这些适配器
        搜索，否则只有咪咕（自带接口）有结果，跨平台下载兜底也会一起失效。
        """
        cls = self._backend_class(name)
        if cls is None:
            return None
        settings = self._backend_settings(name)
        # 旧配置里可能没有新加的字段，缺键会让适配器初始化直接抛异常，
        # 所以先用 schema 默认值兜底，再把用户配置盖上去。
        for key, value in self._platform_defaults(name).items():
            settings.setdefault(key, value)
        config = SimpleNamespace(
            players=SimpleNamespace(**{name: SimpleNamespace(**settings)}),
            temp_dir=getattr(self.cfg, "temp_dir", Path.cwd()),
        )
        try:
            return cls(config)
        except Exception as exc:
            logger.warning(f"LX could not initialize {name}: {exc}")
            return None

    def _platform_defaults(self, name: str) -> dict[str, Any]:
        """Read one platform's schema defaults, used to fill missing config keys."""
        loader = getattr(self.cfg, "_template_defaults", None)
        if not callable(loader):
            return {}
        try:
            entries = loader("platforms") or []
        except Exception:
            return {}
        for entry in entries:
            if entry.get("__template_key") == name:
                return dict(entry)
        return {}

    def _backend_settings(self, name: str) -> dict[str, Any]:
        """Load a backend's settings from the live config or the platforms table."""
        item = getattr(getattr(self.cfg, "players", None), name, None)
        if item is not None:
            raw = getattr(item, "raw_data", None)
            if callable(raw):
                return dict(raw())
            return {
                key: getattr(item, key, None)
                for key in (
                    "enable",
                    "priority",
                    "trigger_words",
                    "base_url",
                    "api_token",
                    "region",
                    "uin",
                    "cookies",
                    "proxy",
                    "enc_sec_key",
                    "enc_params",
                    "quality",
                    "default_sub_source",
                )
            }

        for entry in getattr(self.cfg, "platforms", None) or []:
            if entry.get("__template_key") == name:
                settings = dict(entry)
                break
        else:
            settings = {}
        settings["__template_key"] = name
        return settings

    def _backend_for_params(self, params: dict[str, str] | None) -> BaseMusicPlayer | None:
        """Choose the fallback source adapter for a set of LX params."""
        if not params:
            return None
        sub_source = params.get("platform", "")
        backend_names = self.SOURCE_BACKENDS.get(sub_source, ())
        for backend_name in backend_names:
            backend = self._backend(backend_name)
            if backend is not None:
                return backend
        return None

    # ---------- subscription ----------

    async def _ensure_subscription(self) -> dict | None:
        """Load and cache the active LX source, remote or local."""
        if self._script_depth and self._subscription:
            # 跨脚本上下文里正在用临时 profile，不能被订阅刷新覆盖
            return self._subscription
        url = (getattr(self.platform_cfg, "subscription_url", "") or "").strip()
        now = time.time()
        ttl = self.SUBSCRIPTION_TTL_SECONDS if url else self.STATIC_TTL_SECONDS
        if self._subscription and now - self._subscription_checked_at < ttl:
            return self._subscription
        self._subscription_checked_at = now

        if not url:
            self._subscription = self._load_static_source()
            return self._subscription

        try:
            result = await self._request(
                url,
                headers={
                    "User-Agent": "lx-music-request/1.0.0",
                    "Accept": "text/javascript,application/json,*/*",
                },
            )
            script = await self._subscription_text(result)
            if not script:
                raise ValueError("subscription returned no script body")
            parsed = self._parse_subscription(script)
            if not parsed:
                raise ValueError("could not parse API_BASE/CARD_KEY from subscription")
            parsed.setdefault("channels", ["toside"])
            parsed["origin"] = "subscription"
            parsed["name"] = urlparse(url).hostname or "订阅音源"
            self._subscription = parsed
            logger.info(
                f"LX subscription loaded: {parsed['api_base']} "
                f"platforms={','.join(parsed['platforms'])}"
            )
        except Exception as exc:
            logger.warning(f"LX subscription load failed: {exc}; trying built-in source")
            self._subscription = self._load_static_source()
        return self._subscription

    def _load_static_source(self) -> dict | None:
        """Prefer an imported local script, then the bundled built-in source."""
        return self._load_local_source() or self._load_builtin()

    def _load_local_source(self) -> dict | None:
        """Read the selected import and rebuild its service metadata."""
        store = self._source_store()
        if store is None:
            return None
        item = store.active()
        if item is None:
            return None

        parsed = None
        script = store.read_script(str(item.get("id") or ""))
        if script:
            parsed = self._parse_subscription(script)

        api_base = str((parsed or {}).get("api_base") or item.get("api_base") or "")
        card_key = str((parsed or {}).get("card_key") or item.get("card_key") or "")
        runtime = str(
            (parsed or {}).get("runtime") or item.get("runtime") or ""
        ).strip().lower()
        platforms = (parsed or {}).get("platforms") or tuple(
            str(value).strip().lower() for value in item.get("platforms") or ()
        )
        qualities = (parsed or {}).get("qualities") or {
            str(key).strip().lower(): tuple(str(value).strip().lower() for value in values)
            for key, values in (item.get("qualities") or {}).items()
            if isinstance(values, list)
        }
        if runtime == "node":
            if not qualities:
                logger.warning(f"LX local runtime script has no qualities: {item.get('id')}")
                return None
            return {
                "id": str(item.get("id") or ""),
                "local_id": str(item.get("id") or ""),
                "api_base": "",
                "card_key": "",
                "platforms": tuple(platforms) or tuple(qualities),
                "qualities": qualities,
                "channels": ["lx_runtime"],
                "runtime": "node",
                "script_url": str(parsed.get("homepage") or item.get("source_url") or ""),
                "name": str(item.get("name") or item.get("id")),
                "origin": "local",
                "version": str((parsed or {}).get("version") or item.get("version") or ""),
            }
        if not api_base and not card_key:
            logger.warning(f"LX local source has no endpoint: {item.get('id')}")
            return None

        channels = [
            str(value).strip().lower()
            for value in (parsed or {}).get("channels") or ["toside"]
        ]
        return {
            "api_base": api_base.strip().rstrip("/"),
            "card_key": card_key.strip(),
            "platforms": tuple(platforms),
            "qualities": qualities,
            "channels": channels,
            "name": str(item.get("name") or item.get("id")),
            "origin": "local",
            "version": str((parsed or {}).get("version") or item.get("version") or ""),
        }

    def _load_builtin(self, script_id: str | None = None) -> dict | None:
        """Load one of the LX scripts bundled with the plugin.

        Args:
            script_id: 指定要加载的内置脚本 ID；缺省用当前配置的脚本。
                跨脚本回退时传入其他脚本 ID 临时切换。
        """
        selected = canonical_builtin_id(
            script_id or getattr(self.platform_cfg, "builtin_source", "") or ""
        )
        if selected in ("", "none", "manual"):
            return None
        cache = getattr(self, "_builtin_cache", None)
        if not isinstance(cache, dict):
            cache = {}
            self._builtin_cache = cache
        cached = cache.get(selected)
        if cached is not None:
            return cached
        manifest = Path(__file__).resolve().parents[2] / "builtin_lx" / "sources.json"
        try:
            profiles = json.loads(manifest.read_text(encoding="utf-8-sig"))
        except Exception as exc:
            logger.warning(f"LX built-in manifest could not be loaded: {exc}")
            return None

        profile = next(
            (item for item in profiles if str(item.get("id", "")).lower() == selected),
            None,
        )
        if not isinstance(profile, dict):
            logger.warning(f"Unknown built-in LX source: {selected!r}")
            return None

        channels = tuple(
            str(item).strip().lower()
            for item in profile.get("channels") or ()
            if str(item).strip().lower() in RESOLVERS
        )
        runtime = str(profile.get("runtime") or "").strip().lower()
        script_url = str(profile.get("script_url") or "").strip()
        if runtime or script_url:
            raw_qualities = profile.get("qualities") or {}
            loaded = {
                "id": selected,
                "api_base": "",
                "card_key": "",
                "platforms": tuple(
                    str(value).strip().lower() for value in profile.get("platforms", ())
                ),
                "qualities": {
                    str(key).strip().lower(): tuple(
                        str(value).strip().lower() for value in values
                    )
                    for key, values in raw_qualities.items()
                    if isinstance(values, (list, tuple))
                },
                "channels": list(channels or ("lx_runtime",)),
                "runtime": runtime or "node",
                "script_url": script_url,
                "file": str(profile.get("file") or "").strip(),
                "name": str(profile.get("name") or selected),
                "origin": "builtin",
            }
            cache[selected] = loaded
            return loaded
        if channels:
            # 通道型内置音源：不需要脚本文件，解析由插件原生的公共接口完成
            loaded = {
                "api_base": "",
                "card_key": "",
                "platforms": tuple(
                    str(value).strip().lower() for value in profile.get("platforms", ())
                ),
                "qualities": {
                    platform: tuple(
                        profile_qualities(channels, platform, self.QUALITY_LIMITS.get(platform, self.supported_audio_qualities))
                    )
                    for platform in profile.get("platforms", ())
                },
                "channels": list(channels),
                "name": str(profile.get("name") or selected),
                "origin": "builtin",
            }
            cache[selected] = loaded
            return loaded

        script = Path(__file__).resolve().parents[2] / "builtin_lx" / str(profile.get("file", ""))
        if not script.is_file():
            logger.warning(f"Built-in LX script is missing: {script.name}")
            return None

        qualities = profile.get("qualities") or {}
        loaded = {
            "api_base": str(profile.get("api_base") or "").strip().rstrip("/"),
            "card_key": str(profile.get("card_key") or "").strip(),
            "platforms": tuple(
                str(value).strip().lower() for value in profile.get("platforms", ())
            ),
            "qualities": {
                str(key).strip().lower(): tuple(str(value).strip().lower() for value in values)
                for key, values in qualities.items()
                if isinstance(values, list)
            },
            "channels": ["toside"],
            "name": str(profile.get("name") or selected),
            "origin": "builtin",
        }
        # 跨脚本回退会反复加载同一个脚本，缓存 profile 省掉重复读盘
        cache[selected] = loaded
        return loaded

    # ---------- local sources ----------

    def _source_store(self) -> LxSourceStore | None:
        """Return the import store, or None when no data directory is available."""
        data_dir = getattr(self.cfg, "data_dir", None)
        if not data_dir:
            return None
        return LxSourceStore(Path(data_dir))

    @staticmethod
    def _mask_key(value: str) -> str:
        """Mask a card key so the console can show it without leaking it."""
        text = (value or "").strip()
        if not text:
            return ""
        if len(text) <= 8:
            return "•" * len(text)
        return f"{text[:4]}{'•' * 6}{text[-4:]}"

    def describe_source(self) -> dict[str, Any]:
        """Describe the effective service without making any network request."""
        subscribed = bool(
            (getattr(self.platform_cfg, "subscription_url", "") or "").strip()
        )
        current = self._subscription
        if current is None and not subscribed:
            current = self._load_static_source()

        if current:
            origin = str(current.get("origin") or "manual")
            channels = [str(item) for item in current.get("channels") or ["toside"]]
            api_base = str(current.get("api_base") or "")
            if not api_base and "toside" in channels:
                api_base = self.DEFAULT_API_BASE
            name = str(current.get("name") or "")
            platforms = [str(value) for value in current.get("platforms") or ()]
            card = str(
                current.get("card_key")
                or (getattr(self.platform_cfg, "api_token", "") or "").strip()
                or (self.DEFAULT_CARD_KEY if "toside" in channels else "")
            )
        else:
            origin = "subscription" if subscribed else "manual"
            channels = ["toside"]
            api_base = (getattr(self.platform_cfg, "base_url", "") or self.DEFAULT_API_BASE)
            name = ""
            platforms = list(self.SOURCE_BACKENDS)
            card = self._card_key()

        return {
            "origin": origin,
            "name": name,
            "api_base": api_base.rstrip("/"),
            "card_key": self._mask_key(card),
            "platforms": platforms,
            "channels": channels,
            "runtime": str((current or {}).get("runtime") or ""),
            "version": str((current or {}).get("version") or ""),
            "channel_health": self._channel_health.snapshot(),
            "subscription": subscribed,
            "builtin": canonical_builtin_id(
                getattr(self.platform_cfg, "builtin_source", "") or ""
            ),
            "builtin_options": self.builtin_options(),
            "pending": subscribed and self._subscription is None,
            "items": self.local_sources(),
        }

    def builtin_options(self) -> list[dict[str, Any]]:
        """List every bundled source profile with its current selection state."""
        manifest = Path(__file__).resolve().parents[2] / "builtin_lx" / "sources.json"
        try:
            profiles = json.loads(manifest.read_text(encoding="utf-8-sig"))
        except Exception as exc:
            logger.warning(f"LX built-in manifest could not be loaded: {exc}")
            return []
        selected = canonical_builtin_id(
            getattr(self.platform_cfg, "builtin_source", "") or ""
        )
        options: list[dict[str, Any]] = []
        for item in profiles:
            if not isinstance(item, dict):
                continue
            item_id = str(item.get("id") or "")
            if not item_id:
                continue
            channels = item.get("channels") or []
            options.append(
                {
                    "id": item_id,
                    "name": str(item.get("name") or item_id),
                    "desc": str(item.get("desc") or ""),
                    "channels": [str(value) for value in channels],
                    "platforms": [str(value) for value in item.get("platforms") or ()],
                    "active": item_id.lower() == selected,
                }
            )
        return options

    def activate_builtin(self, source_id: str) -> None:
        """Switch the bundled built-in source and clear the cached selection.

        Args:
            source_id: The ``id`` of a bundled source, or empty to use the
                configured default. Unknown IDs raise ``ValueError``.
        """
        source_id = canonical_builtin_id(source_id)
        valid = {item["id"] for item in self.builtin_options()}
        if source_id and source_id not in valid:
            raise ValueError(f"未知的内置音源：{source_id}")
        # 清掉订阅/本地导入的优先级，让内置音源生效
        self.platform_cfg.builtin_source = source_id or ""
        self.reset_source()

    def local_sources(self) -> list[dict[str, Any]]:
        """List imported scripts with their parsed endpoint and selection state."""
        store = self._source_store()
        if store is None:
            return []
        active = store.active_id()
        items = []
        for item in store.items():
            item_id = str(item.get("id") or "")
            items.append(
                {
                    "id": item_id,
                    "name": str(item.get("name") or item_id),
                    "api_base": str(item.get("api_base") or ""),
                    "card_key": self._mask_key(str(item.get("card_key") or "")),
                    "platforms": [str(value) for value in item.get("platforms") or ()],
                    "runtime": str(item.get("runtime") or ""),
                    "version": str(item.get("version") or ""),
                    "author": str(item.get("author") or ""),
                    "source_url": str(item.get("source_url") or ""),
                    "imported_at": int(item.get("imported_at") or 0),
                    "bytes": int(item.get("bytes") or 0),
                    "active": item_id == active,
                }
            )
        return items

    def import_source(self, name: str, script: str, *, source_url: str = "") -> dict[str, Any]:
        """Parse an LX script, store it, and make it the active source.

        Supports both gateway scripts (API_BASE / CARD_KEY / MUSIC_QUALITY)
        and self-contained LX runtime scripts (sourceConfig / inited.sources).

        Raises:
            ValueError: If the script is empty or has neither an endpoint nor
                a runtime capability declaration.
        """
        store = self._source_store()
        if store is None:
            raise ValueError("数据目录不可用，无法导入音源")
        text = (script or "").strip()
        if not text:
            raise ValueError("脚本内容为空")
        parsed = self._parse_subscription(text)
        if parsed is None:
            raise ValueError("脚本里没有找到 LX 服务地址或运行时能力声明，无法用于本插件")

        meta = parse_script_metadata(text)
        runtime = str(parsed.get("runtime") or "").strip().lower()
        display_name = (
            (name or "").strip()
            or str(meta.get("name") or "").strip()
            or str(parsed.get("name") or "").strip()
        )
        platforms = list(parsed.get("platforms") or ()) or list(self.SOURCE_BACKENDS)
        qualities = {
            str(key): [str(value) for value in values]
            for key, values in (parsed.get("qualities") or {}).items()
        }
        if runtime == "node":
            if not qualities:
                raise ValueError("脚本没有声明任何可用平台/音质")
            api_base = ""
            card_key = ""
            platforms = list(qualities)
        else:
            api_base = str(parsed.get("api_base") or "").rstrip("/")
            if not api_base:
                # 只有卡密时沿用当前服务地址，等价于在同一个网关上换一张卡
                api_base = self._api_base()
            card_key = str(parsed.get("card_key") or "")
        item = store.add(
            text,
            name=display_name,
            api_base=api_base,
            card_key=card_key,
            platforms=platforms,
            qualities=qualities,
            runtime=runtime,
            source_url=source_url,
            version=str(meta.get("version") or ""),
            author=str(meta.get("author") or ""),
            description=str(meta.get("description") or ""),
        )
        self.reset_source()
        target = "LX 运行时" if runtime == "node" else api_base
        logger.info(f"LX local source imported: {item['name']} -> {target}")
        return item

    async def import_source_url(self, url: str, name: str = "") -> dict[str, Any]:
        """Download an LX script from an http(s) URL and import it.

        Raises:
            ValueError: If the URL is invalid, unreachable, or not a script.
        """
        target = str(url or "").strip()
        if not target:
            raise ValueError("请输入脚本链接")
        if not is_public_http_url(target):
            raise ValueError("脚本链接无效或指向本机/内网地址")
        try:
            result = await self._request(
                target,
                headers={
                    "User-Agent": "lx-music-request/1.0.0",
                    "Accept": "text/javascript,application/javascript,*/*",
                },
                timeout=15,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 上报可读错误
            raise ValueError(f"脚本下载失败：{type(exc).__name__}: {exc}") from exc
        if isinstance(result, dict):
            # 兼容返回 {script: "..."} / {content: "..."} 的中间层
            for key in ("script", "content", "js", "body"):
                if isinstance(result.get(key), str) and result[key].strip():
                    result = result[key]
                    break
        script = result if isinstance(result, str) else ""
        if not script.strip():
            raise ValueError("脚本下载失败：返回内容为空")
        if len(script.encode("utf-8")) > self.RUNTIME_SCRIPT_MAX_BYTES:
            raise ValueError("脚本超过 2 MB，无法导入")
        if not looks_like_script(script):
            raise ValueError("下载内容不是 LX 脚本（可能是网页或错误页）")
        fallback_name = name
        if not fallback_name:
            path = urlparse(target).path
            fallback_name = Path(path).stem[:40] if path else ""
        item = self.import_source(fallback_name, script, source_url=target)
        return item

    def remove_source(self, item_id: str) -> bool:
        """Delete one imported source and invalidate the cached selection."""
        store = self._source_store()
        if store is None:
            return False
        removed = store.remove(str(item_id))
        if removed:
            self.reset_source()
        return removed

    def activate_source(self, item_id: str) -> None:
        """Select an imported source, or fall back to the config when empty."""
        store = self._source_store()
        if store is None:
            raise ValueError("数据目录不可用，无法切换音源")
        store.set_active(str(item_id))
        self.reset_source()

    def reset_source(self) -> None:
        """Drop the cached source so the next request re-reads the selection."""
        self._subscription = None
        self._subscription_checked_at = 0.0
        self._cross_cache.clear()
        self._channel_health.reset()
        if isinstance(self._runtime_script_cache, dict):
            self._runtime_script_cache.clear()

    async def _subscription_text(self, result: object, depth: int = 0) -> str | None:
        """Extract script text from a raw response or a JSON wrapper."""
        if depth > 2:
            return None
        if isinstance(result, str):
            return result if result.strip() else None
        if not isinstance(result, dict):
            return None

        code = result.get("code")
        if code not in (None, 200, "200"):
            raise ValueError(str(result.get("message") or result.get("msg") or code))

        data = result.get("data")
        if isinstance(data, str):
            return data
        if isinstance(data, dict):
            for key in ("script", "content", "js", "body"):
                if isinstance(data.get(key), str) and data[key].strip():
                    return data[key]
            followed = data.get("url") or data.get("downloadUrl")
            if isinstance(followed, str) and followed.startswith(("http://", "https://")):
                return await self._subscription_text(
                    await self._request(
                        followed,
                        headers={"User-Agent": "lx-music-request/1.0.0"},
                    ),
                    depth + 1,
                )
        for key in ("script", "content", "js", "body"):
            if isinstance(result.get(key), str) and result[key].strip():
                return result[key]
        return None

    def _parse_subscription(self, script: str) -> dict | None:
        """Parse service settings from an LX JavaScript source.

        兼容三种写法：API_BASE / API_SERVERS（toside 网关）、API_URL +
        X-Request-Key（Huibq 风格 /url/{source}/{id}/{quality}），以及纯
        MUSIC_QUALITY 声明。
        """
        api_base = None
        match = self.API_BASE_RE.search(script)
        if match:
            api_base = match.group(1)
        else:
            url_match = self.API_URL_RE.search(script)
            if url_match:
                api_base = url_match.group(1)
        if not api_base:
            servers = self.API_SERVERS_RE.search(script)
            if servers:
                try:
                    candidates = json.loads(servers.group(2))
                except (TypeError, ValueError):
                    candidates = []
                if isinstance(candidates, list):
                    urls = [str(item) for item in candidates if str(item).startswith(("http://", "https://"))]
                    api_base = next(
                        (url for url in urls if url.startswith("https://")),
                        urls[0] if urls else None,
                    )

        card_match = self.CARD_KEY_RE.search(script)
        quality_match = self.MUSIC_QUALITY_RE.search(script)
        if not api_base and not card_match:
            # 社区 LX 运行时脚本（sourceConfig / inited.sources）没有网关地址，
            # 由 Node 桥执行；解析出声明的平台与音质后作为本地运行时音源使用。
            runtime = runtime_profile_from_script(script)
            if runtime is None:
                return None
            meta = parse_script_metadata(script)
            profile = dict(runtime)
            profile["name"] = profile.get("name") or meta.get("name", "")
            for key in ("version", "author", "description", "homepage"):
                if meta.get(key):
                    profile[key] = meta[key]
            profile["api_base"] = ""
            profile["card_key"] = ""
            return profile

        channels = ["toside"]
        card_key = card_match.group(1).strip() if card_match else ""
        if api_base and self.HUIBQ_PROTOCOL_RE.search(script):
            # Huibq 风格：GET {base}/url/{source}/{songId}/{quality}，X-Request-Key 鉴权
            key_match = self.API_KEY_RE.search(script)
            channels = ["huibq"]
            card_key = card_key or (key_match.group(1).strip() if key_match else "share-v3")

        qualities: dict[str, tuple[str, ...]] = {}
        platforms: list[str] = []
        if quality_match:
            try:
                raw = json.loads(quality_match.group(2))
            except (TypeError, ValueError):
                raw = {}
            if isinstance(raw, dict):
                for platform, values in raw.items():
                    if not isinstance(values, list):
                        continue
                    key = str(platform).strip().lower()
                    qualities[key] = tuple(str(value).strip().lower() for value in values)
                    platforms.append(key)

        if not platforms:
            platforms = list(self.SOURCE_BACKENDS)

        return {
            "api_base": (api_base or "").rstrip("/"),
            "card_key": card_key,
            "platforms": tuple(platforms),
            "qualities": qualities,
            "channels": channels,
        }

    # ---------- LX service helpers ----------

    # ---------- 三级回退配置 ----------

    def _fallback_settings(self) -> tuple[list[str], list[str], dict[str, str]]:
        """读取跨平台顺序、跨脚本顺序、各平台指定音源。

        配置字段位于 lx_settings，缺省时给出保守默认值；任何异常输入都
        降级为默认，不让配置错误影响点歌主链路。
        """
        settings = getattr(self.cfg, "lx_settings", None)
        raw_platform = str(getattr(settings, "platform_order", "") or "")
        raw_script = str(getattr(settings, "script_order", "") or "")
        raw_sources = str(getattr(settings, "platform_sources", "") or "")
        try:
            from ..fallback_plan import (
                parse_platform_order,
                parse_platform_sources,
                parse_script_order,
            )

            platforms = parse_platform_order(raw_platform)
            scripts = []
            for item in parse_script_order(raw_script):
                canonical = canonical_builtin_id(item)
                if canonical and canonical not in scripts:
                    scripts.append(canonical)
            sources = {
                platform: canonical_builtin_id(script)
                for platform, script in parse_platform_sources(raw_sources).items()
            }
        except Exception as exc:  # pragma: no cover - 防御性
            logger.debug(f"LX 回退配置解析失败，用默认值：{exc}")
            from ..fallback_plan import DEFAULT_PLATFORM_ORDER

            platforms = list(DEFAULT_PLATFORM_ORDER)
            scripts = []
            sources = {}
        return platforms, scripts, sources

    def _fallback_strategy(self) -> str:
        """读取「跨脚本 vs 降级」优先级；配置异常时回落到同脚本先降级。"""
        settings = getattr(self.cfg, "lx_settings", None)
        try:
            return parse_strategy(getattr(settings, "fallback_strategy", ""))
        except Exception as exc:  # pragma: no cover - 防御性
            logger.debug(f"LX 回退策略解析失败，用默认值：{exc}")
            return parse_strategy(None)

    def _plan_qualities(self, requested: str) -> list[str]:
        """生成计划用的降级音质序列（不高于请求音质，按配置的降级模式）。"""
        return build_quality_chain(
            self._normalize_quality(requested),
            self.QUALITY_ORDER,
            self._quality_fallback_mode(),
        )

    def _ordered_scripts(
        self, script_order: list[str], platform_sources: dict[str, str] | None = None
    ) -> list[str]:
        """构造跨脚本尝试序列：空串（当前音源）在前，自定义脚本在后。

        当前配置的脚本、订阅或本地源用空串表示，保证第一轮总是沿用现状；
        当前脚本 ID 不重复出现在切换列表里。``platform_sources`` 里各平台
        指定的脚本也会加入序列——这样跨平台轮失败后，能切到该平台指定脚本
        再试一轮。``script_order`` 写成 ``all`` 时展开为全部已启用内置脚本
        （按内置清单顺序）。
        """
        current = canonical_builtin_id(
            getattr(self.platform_cfg, "builtin_source", "") or ""
        )
        result: list[str] = [""]
        normalized_order = [canonical_builtin_id(item) for item in script_order]
        expanded = normalized_order
        if any(item == "all" for item in expanded):
            expanded = [
                canonical_builtin_id(str(item.get("id") or ""))
                for item in self.builtin_options()
            ]
        # 自定义顺序优先，其后补上各平台指定但没写进顺序的脚本
        tail = list(expanded) + [
            canonical_builtin_id(value)
            for value in (platform_sources or {}).values()
        ]
        for script in tail:
            script = str(script).strip().lower()
            if script in ("", "none", "manual", "auto"):
                continue
            if script == current or script in result:
                continue
            if not self._use_script_available(script):
                continue
            result.append(script)
        return result

    def _use_script_available(self, script_id: str) -> bool:
        """指定脚本是否有可用 profile（避免无谓地进入切换上下文）。"""
        try:
            return self._load_builtin(script_id) is not None
        except Exception:
            return False

    @asynccontextmanager
    async def _script_context(self, script_id: str):
        """临时切换到另一个内置脚本解析，退出后恢复当前订阅。

        跨脚本回退时只换解析网关（api_base / card_key / channels），搜索仍走
        官方后端、候选可复用。script_id 为空表示沿用当前音源，不做切换。
        """
        if not script_id:
            yield
            return
        previous = self._subscription
        previous_checked = self._subscription_checked_at
        profile = self._load_builtin(script_id)
        if profile is None:
            yield
            return
        self._subscription = profile
        self._subscription_checked_at = time.time()
        self._script_depth += 1
        try:
            yield
        finally:
            self._script_depth = max(0, self._script_depth - 1)
            self._subscription = previous
            self._subscription_checked_at = previous_checked

    def _quality_chain_for_script(
        self, profile: dict | None, platform: str, preferred: str
    ) -> list[str]:
        """按指定 profile 声明的音质档位生成降级链。

        跨脚本时 profile 可能是临时脚本，不能用 self._subscription；
        这里显式接收 profile，缺省回退到类级音质上限。
        """
        subscribed = (profile or {}).get("qualities") or {}
        allowed = (
            subscribed.get(platform)
            or self.QUALITY_LIMITS.get(platform, self.supported_audio_qualities)
        )
        return build_quality_chain(
            self._normalize_quality(preferred), allowed, self._quality_fallback_mode()
        )

    # ---------- LX service helpers ----------

    def _api_base(self) -> str:
        """Return the subscribed or manually configured service root."""
        subscribed = (self._subscription or {}).get("api_base")
        if subscribed:
            return str(subscribed).strip().rstrip("/")
        return (self.platform_cfg.base_url or self.DEFAULT_API_BASE).strip().rstrip("/")

    def _card_key(self) -> str:
        """Return the subscribed or manually configured card key."""
        subscribed = (self._subscription or {}).get("card_key")
        if subscribed:
            return str(subscribed).strip()
        return (self.platform_cfg.api_token or "").strip() or self.DEFAULT_CARD_KEY

    def _service_headers(self) -> dict[str, str]:
        """Build request headers expected by LX service endpoints."""
        card = self._card_key()
        header_key = card if card.isascii() else f"utf8:{quote(card, safe='')}"
        return {
            "User-Agent": "lx-music-request/1.0.0",
            "Accept": "application/json",
            "X-Card-Key": header_key,
        }

    def _query(self, params: dict[str, Any]) -> str:
        """Encode query parameters, skipping empty values."""
        return urlencode(
            {key: value for key, value in params.items() if value not in (None, "")}
        )


    async def _fetch_direct_lyric(self, params: dict[str, str]) -> str | None:
        """Try the GDStudio lyric API before the LX service."""
        sub_source = params.get("platform", "")
        source = self.GD_SOURCE_MAP.get(sub_source)
        song_id = params.get("songmid") or params.get("songId") or ""
        if not source or not song_id:
            return None
        query = urlencode({"types": "lyric", "source": source, "id": song_id})
        try:
            result = await self._request(
                f"https://music-api.gdstudio.xyz/api.php?{query}"
            )
        except Exception as exc:
            logger.debug(f"LX direct lyric lookup failed: {exc}")
            return None
        if not isinstance(result, dict):
            return None
        lyric = result.get("lyric")
        return lyric if isinstance(lyric, str) and lyric.strip() else None

    async def _fetch_service_lyric(self, params: dict[str, str]) -> str | None:
        """Fetch lyrics through the LX service info endpoint."""
        query = dict(params)
        query["action"] = "lyric"
        query["key"] = self._card_key()
        try:
            result = await self._request(
                f"{self._api_base()}/api/music/info?{self._query(query)}",
                headers=self._service_headers(),
            )
        except Exception as exc:
            logger.debug(f"LX service lyric lookup failed: {exc}")
            return None
        if not isinstance(result, dict) or result.get("code") not in (None, 200, "200"):
            return None
        data = result.get("data") if isinstance(result.get("data"), dict) else result
        lyric = data.get("lyric") or data.get("lrc")
        return lyric if isinstance(lyric, str) and lyric.strip() else None
