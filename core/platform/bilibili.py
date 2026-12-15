"""哔哩哔哩音源：搜索 + playurl DASH 解析 + 字幕歌词。

只实现点歌所需的最小能力：搜索、取播放地址、歌词、评论。

B 站接口要点：
- 搜索/取流需要 WBI 签名（nav 接口的 img_key/sub_key 混淆后 md5）；
- 未登录时用 buvid3 指纹可降低风控概率；可选填 SESSDATA Cookie 解锁高音质；
- playurl 的 DASH 音轨按 id 区分音质：30251=Hi-Res FLAC、30280=192K、
  30232=132K、30216=64K；杜比(ec-3)需外部解码，这里主动回落 192K；
- DASH 音频地址带时效，且 CDN 校验 Referer=bilibili.com。
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import json
import re
import time
from typing import Any, ClassVar
from urllib.parse import quote, urlencode, urlparse

import aiohttp
from astrbot.api import logger

from ..config import PluginConfig
from ..model import Platform, Song
from .base import BaseMusicPlayer

API = "https://api.bilibili.com"
REFERER = "https://www.bilibili.com"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/126.0.0.0 Safari/537.36"
)

# WBI 签名混淆表（来自 B 站公开接口约定）
WBI_TAB: tuple[int, ...] = (
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49,
    33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40,
    61, 26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11,
    36, 20, 34, 44, 52,
)

# 音轨 id -> 音质档位
AUDIO_ID_QUALITY: dict[int, str] = {
    30251: "hires",
    30280: "exhigh",
    30232: "standard",
    30216: "standard",
}

# 配置音质 -> 期望的 B 站音轨 id（由高到低）
QUALITY_IDS: dict[str, tuple[int, ...]] = {
    "hires": (30251, 30280, 30232, 30216),
    "lossless": (30251, 30280, 30232, 30216),
    "exhigh": (30280, 30232, 30216),
    "standard": (30232, 30216, 30280),
}
QUALITY_ALIASES: dict[str, str] = {
    "128": "standard", "128k": "standard", "standard": "standard",
    "192": "exhigh", "192k": "exhigh",
    "320": "exhigh", "320k": "exhigh", "exhigh": "exhigh",
    "flac": "lossless", "lossless": "lossless", "无损": "lossless",
    "hires": "hires", "hi-res": "hires", "24bit": "hires", "flac24bit": "hires",
    "master": "hires", "母带": "hires",
}
SEARCH_ORDERS: dict[str, str] = {
    "totalrank": "totalrank", "综合排序": "totalrank",
    "click": "click", "最多播放": "click",
    "pubdate": "pubdate", "最新发布": "pubdate",
}


def _to_query(params: dict[str, Any]) -> str:
    """按 key 排序的 URL 查询串，与脚本 toQuery 一致。"""
    pairs = []
    for key in sorted(params):
        value = params[key]
        if value is None or value == "":
            continue
        pairs.append(f"{quote(str(key), safe='')}={quote(str(value), safe='')}")
    return "&".join(pairs)


def _mixin_key(img_key: str, sub_key: str) -> str:
    raw = img_key + sub_key
    return "".join(raw[i] for i in WBI_TAB if i < len(raw))[:32]


def _key_from_url(url: str) -> str:
    name = (url or "").rsplit("/", 1)[-1]
    return name.split(".")[0]


def _strip_html(value: Any) -> str:
    text = html.unescape(re.sub(r"<[^>]*>", "", str(value or "")))
    return re.sub(r"\s+", " ", text).strip()


def _fix_cover(url: Any) -> str | None:
    text = str(url or "").strip()
    if not text:
        return None
    if text.startswith("//"):
        return "https:" + text
    if text.startswith("http://"):
        return "https://" + text[7:]
    return text if text.startswith("https://") else None


def _parse_duration_ms(value: Any) -> int | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return int(value * 1000 if value < 100000 else value)
    text = str(value or "").strip()
    if not text:
        return None
    parts = text.split(":")
    try:
        if len(parts) == 2:
            return (int(parts[0]) * 60 + int(float(parts[1]))) * 1000
        if len(parts) == 3:
            return (int(parts[0]) * 3600 + int(parts[1]) * 60 + int(float(parts[2]))) * 1000
    except (TypeError, ValueError):
        return None
    return None


def _format_lrc_time(seconds: Any) -> str:
    total_cs = round(max(0, float(seconds or 0)) * 100)
    minutes, rest = divmod(total_cs, 6000)
    secs, cs = divmod(rest, 100)
    return f"{minutes:02d}:{secs:02d}.{cs:02d}"


class BilibiliMusic(BaseMusicPlayer):
    """哔哩哔哩音乐区音源（免登录可用，填 SESSDATA 解锁高音质）。"""

    platform: ClassVar[Platform] = Platform(name="bilibili", display_name="哔哩哔哩")
    supported_audio_qualities: ClassVar[tuple[str, ...]] = (
        "standard", "exhigh", "lossless", "hires",
    )

    HEADERS: ClassVar[dict[str, str]] = {
        "User-Agent": UA,
        "Referer": REFERER,
        "Origin": REFERER,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }

    def __init__(self, config: PluginConfig):
        super().__init__(config)
        self._cookies = self.parse_cookies(self.platform_cfg.cookies)
        self._quality = QUALITY_ALIASES.get(
            str(self.platform_cfg.quality or "").strip().lower(), "exhigh"
        )
        self._search_order = SEARCH_ORDERS.get(
            str(getattr(self.platform_cfg, "search_order", "") or "").strip().lower(),
            "totalrank",
        )
        self._music_only = bool(getattr(self.platform_cfg, "music_only", True))
        self._compat_mp4 = bool(getattr(self.platform_cfg, "compat_mp4", False))
        self._wbi_keys: dict[str, Any] | None = None
        self._buvid: str | None = None
        self._wbi_failed = False

    # ---------- 登录态 / 指纹 ----------

    def is_logged_in(self) -> bool:
        return bool(self._cookies.get("SESSDATA"))

    def refresh_credentials(self) -> None:
        self._cookies = self.parse_cookies(self.platform_cfg.cookies)
        self._buvid = None

    def _cookie_header(self) -> str:
        parts = [f"{k}={v}" for k, v in self._cookies.items()]
        if self._buvid:
            parts.append(self._buvid)
        return "; ".join(parts)

    async def _ensure_buvid(self) -> None:
        """未登录时取 buvid3 指纹，降低搜索/取流触发风控的概率。"""
        if self._buvid is not None or self.is_logged_in():
            return
        self._buvid = ""
        try:
            data = await self._api("/x/frontend/finger/spi", {})
            b3 = str(data.get("b_3") or "")
            if b3:
                b4 = str(data.get("b_4") or "")
                self._buvid = f"buvid3={b3}" + (f"; buvid4={b4}" if b4 else "")
        except Exception as exc:
            logger.debug(f"B站 buvid 指纹获取失败（可忽略）：{exc}")

    # ---------- HTTP / WBI ----------

    async def _raw_json(self, url: str, *, timeout: float = 15) -> dict[str, Any]:
        headers = dict(self.HEADERS)
        cookie = self._cookie_header()
        if cookie:
            headers["Cookie"] = cookie
        session = self._get_session()
        proxy = self.platform_cfg.proxy or None
        for attempt in range(2):
            async with session.get(
                url,
                headers=headers,
                proxy=proxy,
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as resp:
                if resp.status in (412, 429) and attempt == 0:
                    await asyncio.sleep(1.0)
                    continue
                if resp.status != 200:
                    raise RuntimeError(f"B站接口 HTTP {resp.status}")
                try:
                    payload = await resp.json(content_type=None)
                except Exception as exc:
                    raise RuntimeError(f"B站接口返回非 JSON：{exc}") from exc
                if not isinstance(payload, dict):
                    raise RuntimeError("B站接口返回异常结构")
                return payload
        raise RuntimeError("B站接口请求失败")

    async def _api(
        self, path: str, params: dict[str, Any] | None = None, *, wbi: bool = False,
        timeout: float = 15,
    ) -> dict[str, Any]:
        """调用 B 站接口，返回 data 字段；code != 0 抛错。"""
        await self._ensure_buvid()
        query = await self._wbi_query(params or {}) if wbi else _to_query(params or {})
        url = f"{API}{path}" + (f"?{query}" if query else "")
        payload = await self._raw_json(url, timeout=timeout)
        code = payload.get("code")
        if code not in (0, None):
            err = RuntimeError(str(payload.get("message") or "B站接口异常"))
            setattr(err, "bili_code", code)  # noqa: B010
            raise err
        data = payload.get("data")
        return data if isinstance(data, dict) else {}

    async def _wbi_query(self, params: dict[str, Any], *, force: bool = False) -> str:
        """给参数加 wts/w_rid 签名。WBI 不可用时退回普通查询串。"""
        if self._wbi_failed:
            return _to_query(params)
        if force or self._wbi_keys is None:
            try:
                nav = await self._raw_json(f"{API}/x/web-interface/nav", timeout=10)
                wbi = (nav.get("data") or {}).get("wbi_img") or {}
                img = _key_from_url(str(wbi.get("img_url") or ""))
                sub = _key_from_url(str(wbi.get("sub_url") or ""))
                if not img or not sub:
                    raise RuntimeError("WBI 密钥缺失")
                self._wbi_keys = {"img": img, "sub": sub}
            except Exception as exc:
                logger.debug(f"B站 WBI 密钥获取失败，改用旧接口：{exc}")
                self._wbi_failed = True
                return _to_query(params)
        keys = self._wbi_keys or {}
        mixin = _mixin_key(str(keys.get("img", "")), str(keys.get("sub", "")))
        signed = dict(params)
        signed["wts"] = int(time.time())
        raw = _to_query(signed).replace("!'()*", "")
        # JS 的 replace(/[!'()*]/g, encodeURIComponent) 等价于逐个转义这五个字符
        raw = "".join(quote(ch, safe="") if ch in "!'()*" else ch for ch in raw)
        signed["w_rid"] = hashlib.md5((raw + mixin).encode()).hexdigest()
        return _to_query(signed)

    # ---------- 搜索 ----------

    @staticmethod
    def _to_song(item: dict[str, Any]) -> Song | None:
        bvid = str(item.get("bvid") or "")
        aid = str(item.get("aid") or "")
        if not bvid and not aid:
            return None
        owner = item.get("owner") if isinstance(item.get("owner"), dict) else {}
        extra: dict[str, Any] = {
            "bvid": bvid, "aid": aid,
            "cid": str(item.get("cid") or ""),
        }
        return Song(
            id=bvid or f"av{aid}",
            source="bilibili",
            card_type=None,
            name=_strip_html(item.get("title")) or "未命名视频",
            artists=_strip_html(owner.get("name") or item.get("author")) or "哔哩哔哩",
            duration=_parse_duration_ms(item.get("duration")),
            cover_url=_fix_cover(item.get("pic") or item.get("cover")),
            page_url=f"https://www.bilibili.com/video/{bvid}" if bvid else None,
            note=_strip_html(item.get("tname")) or "B站音乐",
            source_params=extra,
        )

    async def fetch_songs(
        self, keyword: str, limit: int, extra: str | None = None
    ) -> list[Song]:
        """搜索 B 站音乐区视频（默认限定音乐区 tid=3）。"""
        del extra
        params: dict[str, Any] = {
            "search_type": "video",
            "keyword": str(keyword or "").strip(),
            "page": 1,
            "page_size": max(1, min(50, limit)),
            "order": self._search_order,
        }
        if self._music_only:
            params["tids"] = 3
        data: dict[str, Any] = {}
        try:
            data = await self._api(
                "/x/web-interface/wbi/search/type", params, wbi=True, timeout=15
            )
        except Exception as exc:
            logger.debug(f"B站 WBI 搜索失败，改用旧接口：{exc}")
        if not data.get("result"):
            try:
                data = await self._api("/x/web-interface/search/type", params)
            except Exception as exc:
                logger.warning(f"B站搜索失败：{exc}")
                return []

        songs: list[Song] = []
        seen: set[str] = set()
        for item in data.get("result") or []:
            if not isinstance(item, dict):
                continue
            song = self._to_song(item)
            if song is None or song.id in seen:
                continue
            seen.add(song.id)
            songs.append(song)
            if len(songs) >= limit:
                break
        return songs

    # ---------- 详情 / 取流 ----------

    async def _video_detail(self, song: Song) -> dict[str, Any]:
        params: dict[str, Any] = {}
        sp = song.source_params or {}
        if sp.get("bvid"):
            params["bvid"] = sp["bvid"]
        elif sp.get("aid"):
            params["aid"] = sp["aid"]
        else:
            return {}
        try:
            return await self._api("/x/web-interface/wbi/view", params, wbi=True)
        except Exception:
            try:
                return await self._api("/x/web-interface/view", params)
            except Exception as exc:
                logger.warning(f"B站视频详情获取失败：{exc}")
                return {}

    async def _ensure_cid(self, song: Song) -> str:
        sp = song.source_params or {}
        if sp.get("cid"):
            return str(sp["cid"])
        detail = await self._video_detail(song)
        cid = detail.get("cid")
        if not cid:
            pages = detail.get("pages")
            if isinstance(pages, list) and pages and isinstance(pages[0], dict):
                cid = pages[0].get("cid")
        if cid:
            song.source_params = {**sp, "cid": str(cid)}
        return str(cid or "")

    @staticmethod
    def _choose_stream(dash: dict[str, Any], requested: str) -> dict[str, Any] | None:
        """按期望音质从 DASH 音轨中选一条；杜比主动回落 192K。"""
        pool: list[dict[str, Any]] = []
        flac = (dash.get("flac") or {}).get("audio")
        if isinstance(flac, dict) and (flac.get("baseUrl") or flac.get("base_url")):
            pool.append(flac)
        for dolby in ((dash.get("dolby") or {}).get("audio") or []):
            if isinstance(dolby, dict) and (dolby.get("baseUrl") or dolby.get("base_url")):
                pool.append(dolby)  # ec-3：由调用方按 192K 标注，实际仍给可选音轨
        for audio in dash.get("audio") or []:
            if isinstance(audio, dict):
                pool.append(audio)
        if not pool:
            return None

        def by_id(candidates: tuple[int, ...]) -> dict[str, Any] | None:
            for wanted in candidates:
                for stream in pool:
                    if int(stream.get("id") or 0) == wanted:
                        return stream
            return None

        ids = QUALITY_IDS.get(requested, QUALITY_IDS["exhigh"])
        stream = by_id(ids)
        if stream is None:
            stream = next(
                (s for s in pool if s.get("baseUrl") or s.get("base_url")), None
            )
        return stream

    @staticmethod
    def _stream_quality(stream: dict[str, Any], requested: str) -> str:
        audio_id = int(stream.get("id") or 0)
        if audio_id == 30251:
            return "Hi-Res FLAC"
        if requested == "hires" and audio_id != 30251:
            logger.info("B站该稿件无 Hi-Res 音轨，按较高档播放")
        return {
            30280: "192K",
            30232: "132K",
            30216: "64K",
        }.get(audio_id, AUDIO_ID_QUALITY.get(audio_id, "标准"))

    async def _play_data(self, params: dict[str, Any]) -> dict[str, Any]:
        try:
            return await self._api("/x/player/wbi/playurl", params, wbi=True, timeout=20)
        except Exception as exc:
            logger.debug(f"B站 WBI 取流失败，改用旧接口：{exc}")
            return await self._api("/x/player/playurl", params, timeout=20)

    async def _mp4_url(self, sp: dict[str, Any], cid: str, qn: int = 32) -> str:
        """DASH 不可用时的兜底：HTML5 MP4 流（含音轨）。"""
        params: dict[str, Any] = {
            "cid": cid, "qn": qn, "fnval": 1, "fnver": 0, "fourk": 0,
            "platform": "html5", "high_quality": 1,
        }
        if sp.get("bvid"):
            params["bvid"] = sp["bvid"]
        elif sp.get("aid"):
            params["aid"] = sp["aid"]
        try:
            data = await self._play_data(params)
        except Exception as exc:
            logger.warning(f"B站 MP4 取流失败：{exc}")
            return ""
        durl = data.get("durl") or []
        if isinstance(durl, list) and durl and isinstance(durl[0], dict):
            return str(durl[0].get("url") or "")
        return ""

    async def fetch_extra(self, song: Song) -> Song:
        """解析可播放音频地址并标注真实音质。"""
        if song.audio_url or not song.id:
            return song
        sp = song.source_params or {}
        cid = await self._ensure_cid(song)
        if not cid:
            logger.warning(f"B站《{song.name}》缺少 cid，无法取流")
            return song

        if self._compat_mp4:
            url = await self._mp4_url(sp, cid, qn=32)
            if url:
                song.audio_url = url
                song.quality = "MP4"
                return song
            logger.debug("B站兼容模式未取到 MP4 流，回退 DASH 音轨")

        params: dict[str, Any] = {
            "cid": cid, "qn": 0, "fnval": 4048, "fnver": 0,
            "fourk": 1, "try_look": 1,
        }
        if sp.get("bvid"):
            params["bvid"] = sp["bvid"]
        elif sp.get("aid"):
            params["aid"] = sp["aid"]
        try:
            data = await self._play_data(params)
        except Exception as exc:
            logger.warning(f"B站 DASH 取流失败，改用 MP4：{exc}")
            url = await self._mp4_url(sp, cid)
            if url:
                song.audio_url = url
                song.quality = "MP4"
            return song

        stream = self._choose_stream(data.get("dash") or {}, self._quality)
        if stream:
            url = stream.get("baseUrl") or stream.get("base_url")
            if url:
                song.audio_url = str(url)
                song.quality = self._stream_quality(stream, self._quality)
                return song

        # 未登录时部分稿件只给低清音轨，用 html5 64K 再救一次
        retry = await self._mp4_url(sp, cid, qn=16)
        if retry:
            song.audio_url = retry
            song.quality = "MP4 64K"
        else:
            logger.warning(f"B站未取到《{song.name}》的音频地址")
        return song

    # ---------- 歌词 / 评论 ----------

    async def fetch_lyrics(self, song: Song) -> Song:
        """取 B 站字幕并转成 LRC（优先中文字幕）。"""
        if song.lyrics or not song.id:
            return song
        sp = song.source_params or {}
        cid = await self._ensure_cid(song)
        aid = sp.get("aid")
        if not aid:
            detail = await self._video_detail(song)
            aid = detail.get("aid")
        if not aid or not cid:
            return song
        try:
            data = await self._api(
                "/x/player/wbi/v2", {"aid": aid, "cid": cid}, wbi=True
            )
        except Exception as exc:
            logger.debug(f"B站字幕信息获取失败：{exc}")
            return song
        subtitles = ((data.get("subtitle") or {}).get("subtitles") or [])
        if not isinstance(subtitles, list) or not subtitles:
            return song
        priority = ("zh-CN", "zh-Hans", "zh", "ai-zh", "zh-Hant")
        picked = None
        for lang in priority:
            picked = next((s for s in subtitles if isinstance(s, dict) and s.get("lan") == lang), None)
            if picked:
                break
        if not picked:
            picked = next(
                (s for s in subtitles if isinstance(s, dict) and str(s.get("lan") or "").startswith("zh")),
                None,
            )
        if not picked:
            picked = next((s for s in subtitles if isinstance(s, dict)), None)
        url = _fix_cover(picked.get("subtitle_url")) if picked else None
        if not url:
            return song
        try:
            payload = await self._raw_json(url, timeout=15)
        except Exception as exc:
            logger.debug(f"B站字幕下载失败：{exc}")
            return song
        lines: list[str] = []
        for row in payload.get("body") or []:
            if not isinstance(row, dict):
                continue
            text = re.sub(r"[♪♫🎵🎶]", "", str(row.get("content") or ""))
            text = re.sub(r"\s+", " ", text).strip()
            if text:
                lines.append(f"[{_format_lrc_time(row.get('from'))}]{text}")
        if lines:
            song.lyrics = "\n".join(lines)
        return song

    async def fetch_comments(self, song: Song) -> Song:
        """取 B 站视频热门评论。"""
        if song.comments or not song.id:
            return song
        sp = song.source_params or {}
        oid = sp.get("aid")
        if not oid:
            detail = await self._video_detail(song)
            oid = detail.get("aid")
        if not oid:
            return song
        try:
            data = await self._api(
                "/x/v2/reply/main",
                {"type": 1, "oid": oid, "mode": 3, "next": 0, "ps": 20},
            )
        except Exception as exc:
            logger.debug(f"B站评论获取失败：{exc}")
            return song
        replies = list(data.get("replies") or [])
        # 置顶评论放在 top_replies，主列表可能为空
        top = data.get("top_replies") or []
        if isinstance(top, list):
            replies = top + replies
        if not replies:
            return song

        def _date(ts: Any) -> str:
            try:
                return time.strftime("%Y-%m-%d", time.localtime(int(ts)))
            except (TypeError, ValueError, OSError):
                return ""

        comments: list[dict[str, Any]] = []
        for reply in replies:
            if not isinstance(reply, dict):
                continue
            raw_content = reply.get("content")
            if isinstance(raw_content, dict):
                content = str(raw_content.get("message") or "")
            else:
                content = str(raw_content or "")
            member = reply.get("member")
            if not content:
                continue
            comments.append({
                "content": content,
                "nickname": member.get("uname", "") if isinstance(member, dict) else "",
                "likedCount": reply.get("like", 0),
                "date": _date(reply.get("ctime")),
            })
        if comments:
            song.comments = comments
        return song
