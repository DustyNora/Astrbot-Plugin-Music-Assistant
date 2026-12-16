from __future__ import annotations

"""Native resolver channels for LX-style music sources.

内置音源脚本是 JS，插件跑不了；但它们背后都只是一组公共解析接口。这里把这些
公共接口逐个实现成 Python 通道，内置音源
profile 只声明自己用哪几条通道、按什么顺序用。每条通道自带健康度统计：连续
失败会进入冷却期，冷却期内自动跳过，避免每首歌都去撞坏掉的接口。
"""

import base64
import json
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable
from urllib.parse import quote, urlencode

RequestFn = Callable[..., Awaitable[Any]]

# LX 平台 -> 各公共接口使用的来源名/参数映射
GD_SOURCE: dict[str, str] = {
    "wy": "netease",
    "tx": "tencent",
    "kg": "kugou",
    "kw": "kuwo",
    "mg": "migu",
}

# 海棠/ChKsZ 风格的档位名（standard/exhigh/lossless/hires/jymaster）
LEVEL_MAP: dict[str, str] = {
    "128k": "standard",
    "320k": "exhigh",
    "flac": "lossless",
    "flac24bit": "hires",
}
CHKSZ_LEVEL_MAP: dict[str, str] = {
    "128k": "standard",
    "320k": "exhigh",
    "flac": "lossless",
    "flac24bit": "jymaster",
}

OIAPI_KEY = "oiapi-ef6133b7-ac2f-dc7d-878c-d3e207a82575"
OIAPI_BR: dict[str, str] = {"128k": "7", "320k": "5", "flac": "4", "flac24bit": "1"}
VKEYS_QUALITY: dict[str, str] = {
    "128k": "6",
    "320k": "8",
    "flac": "10",
    "flac24bit": "11",
}
KUWO_MOBI_BR: dict[str, str] = {
    "128k": "128kmp3",
    "320k": "320kmp3",
    "flac": "2000kflac",
    "flac24bit": "4000kflac",
}
TANG_FIELD: dict[str, str] = {
    "128k": "song_play_url_standard",
    "320k": "song_play_url_hq",
    "flac": "song_play_url_sq",
    "flac24bit": "song_play_url_pq",
}

# 每条通道支持的平台与音质；不在表内 = 不支持。
# 这份表同时是可用性探测与内置音源音质档位的依据。
CHANNEL_SUPPORT: dict[str, dict[str, tuple[str, ...]]] = {
    "gd": {
        "wy": ("128k", "320k", "flac", "flac24bit"),
        "tx": ("128k", "320k", "flac", "flac24bit"),
        "kg": ("128k", "320k", "flac", "flac24bit"),
        "kw": ("128k", "320k", "flac"),
        "mg": ("128k", "320k", "flac"),
    },
    "zddyr": {
        "wy": ("128k", "320k", "flac", "flac24bit"),
        "tx": ("128k", "320k", "flac", "flac24bit"),
        "kg": ("128k", "320k", "flac", "flac24bit"),
        "kw": ("128k", "320k", "flac"),
    },
    "haitang_resolve": {
        "wy": ("128k", "320k", "flac", "flac24bit"),
        "tx": ("128k", "320k", "flac", "flac24bit"),
        "kg": ("128k", "320k", "flac", "flac24bit"),
        "kw": ("128k", "320k", "flac", "flac24bit"),
        "mg": ("128k", "320k", "flac"),
    },
    "haitang_php": {
        "wy": ("128k", "320k", "flac", "flac24bit"),
        "tx": ("128k", "320k", "flac", "flac24bit"),
        "kg": ("128k", "320k", "flac", "flac24bit"),
        "kw": ("128k", "320k", "flac", "flac24bit"),
        "mg": ("128k", "320k", "flac"),
    },
    "nianxin": {
        "wy": ("128k", "320k", "flac", "flac24bit"),
        "tx": ("128k", "320k", "flac", "flac24bit"),
        "kg": ("128k", "320k", "flac", "flac24bit"),
        "kw": ("128k", "320k", "flac", "flac24bit"),
        "mg": ("128k", "320k", "flac"),
    },
    "suyin": {
        "wy": ("128k", "320k", "flac"),
        "tx": ("128k", "320k", "flac", "flac24bit"),
        "kw": ("128k", "320k", "flac"),
    },
    "kuwo_mobi": {
        "kw": ("128k", "320k", "flac", "flac24bit"),
    },
    "tang": {
        "tx": ("128k", "320k", "flac", "flac24bit"),
    },
    "huibq": {
        "wy": ("128k", "320k"),
        "tx": ("128k", "320k"),
        "kg": ("128k", "320k"),
        "kw": ("128k", "320k"),
        "mg": ("128k", "320k"),
    },
    "vkeys": {
        "tx": ("128k", "320k", "flac", "flac24bit"),
    },
    "chksz": {
        "wy": ("128k", "320k", "flac", "flac24bit"),
        "tx": ("128k", "320k", "flac", "flac24bit"),
    },
    "sayqz": {
        "wy": ("128k", "320k", "flac", "flac24bit"),
        "tx": ("128k", "320k", "flac", "flac24bit"),
        "kg": ("128k", "320k", "flac", "flac24bit"),
        "kw": ("128k", "320k", "flac", "flac24bit"),
        "mg": ("128k", "320k", "flac", "flac24bit"),
    },
    "wwwweb": {
        "wy": ("128k", "320k", "flac"),
        "tx": ("128k", "320k", "flac"),
        "kg": ("128k", "320k", "flac"),
        "kw": ("128k", "320k", "flac"),
    },
    "xunhuisi": {"tx": ("128k", "320k")},
    "lzm": {"tx": ("128k", "320k")},
    "yutang": {"wy": ("128k", "320k", "flac")},
    "kangqi": {"wy": ("128k", "320k", "flac")},
    "qjqq": {"wy": ("128k", "320k", "flac")},
    "xcvts_migu": {"mg": ("128k", "320k", "flac")},
    "netease_free": {"wy": ("128k",)},
    # LX 运行时脚本自行声明平台与音质；这里给出栖弦脚本声明的最新能力上限，
    # 最终仍由脚本的 sourceConfig 与实际返回地址决定。
    "lx_runtime": {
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
        "qs": ("128k", "320k", "flac"),
        "mg": (
            "128k", "320k", "flac", "flac24bit", "hires", "master",
            "atmos", "atmos_plus",
        ),
    },
    # toside 不在表内：支持范围跟随音源自身声明
}

UA_MOBILE = (
    "Mozilla/5.0 (Linux; Android 13; Mobile) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Mobile Safari/537.36"
)

ZDDYR_HOSTS = ("https://yy1.zddyr.top", "https://zrcdy.dpdns.org", "https://yy.zddyr.top")
HAITANG_RESOLVE_HOSTS = (
    "https://musicserver.haitangw.cc/v1",
    "https://qt.haitangw.net/v1",
)
NIANXIN_TEMPLATES: dict[str, tuple[str, ...]] = {
    "tx": ("https://music.nxinxz.com/kgqq/tx.php", "https://mcp.nianxinxz.com/share/ceshi/kgqq/tx.php"),
    "kg": ("https://music.nxinxz.com/kgqq/kg.php", "https://mcp.nianxinxz.com/share/ceshi/kgqq/kg.php"),
    "wy": ("https://music.nxinxz.com/wy.php", "https://mcp.nianxinxz.com/share/ceshi/wy.php"),
    "kw": ("https://music.nxinxz.com/kw.php", "https://mcp.nianxinxz.com/share/ceshi/kw.php"),
    "mg": ("https://music.nxinxz.com/mg.php", "https://mcp.nianxinxz.com/share/ceshi/mg.php"),
}
HAITANG_PHP_TEMPLATES: dict[str, str] = {
    "wy": "https://yinyue.haitangw.net/wy/wy.php?type=mp3&id={id}&level={level}",
    "tx": "https://yinyue.haitangw.net/qq/qq_kw.php?type=mp3&id={id}&level={level}",
    "kg": "https://yinyue.haitangw.net/kg/kg_song_kw.php?type=mp3&id={id}&level={level}",
    "kw": "https://yinyue.haitangw.net/kw/kw.php?type=mp3&id={id}&level={level}",
    "mg": "https://yinyue.haitangw.net/mg/migu.php?type=mp3&id={id}&level={level}",
}
CHKSZ_PATHS: dict[str, str] = {
    "wy": "163_music?id=",
    "tx": "qq_music?songmid=",
}


def platform_id(platform: str, ids: dict[str, Any]) -> str:
    """Pick the best song identifier for a platform."""
    keys = {
        "wy": ("songId", "id"),
        "tx": ("songmid", "songId", "id"),
        "kg": ("hash", "songId", "id"),
        "kw": ("rid", "songId", "id"),
        "mg": ("copyrightId", "songId", "id"),
    }
    for key in keys.get(platform, ("songId",)):
        value = str(ids.get(key) or "").strip()
        if value:
            return value
    return ""


def _first_url(value: Any, depth: int = 0) -> str | None:
    """Dig a playable URL out of arbitrary JSON shapes."""
    if depth > 4:
        return None
    if isinstance(value, str):
        return value.strip() if value.startswith(("http://", "https://")) else None
    if isinstance(value, list):
        for item in value:
            found = _first_url(item, depth + 1)
            if found:
                return found
        return None
    if isinstance(value, dict):
        for key in ("url", "music_url", "musicUrl", "link", "play_url", "data"):
            found = _first_url(value.get(key), depth + 1)
            if found:
                return found
    return None


def _pick(data: Any, *paths: str) -> Any:
    """Read ``a.b.c`` style paths from parsed JSON."""
    for path in paths:
        current = data
        for part in path.split("."):
            if isinstance(current, dict) and part in current:
                current = current[part]
            elif isinstance(current, list):
                try:
                    current = current[int(part)]
                except (ValueError, IndexError):
                    current = None
                    break
            else:
                current = None
                break
        if current:
            return current
    return None


async def _get(request: RequestFn, url: str, *, headers: dict | None = None, timeout: float = 10.0):
    return await request(url, headers=headers, timeout=timeout)


async def _post_json(request: RequestFn, url: str, body: dict, *, headers: dict | None = None, timeout: float = 10.0):
    payload = dict(headers or {})
    payload.setdefault("Content-Type", "application/json")
    return await request(url, method="POST", data=json.dumps(body), headers=payload, timeout=timeout)


async def _post_form(request: RequestFn, url: str, body: dict, *, referer: str | None = None, timeout: float = 10.0):
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    if referer:
        headers["Referer"] = referer
    return await request(url, method="POST", data=urlencode(body), headers=headers, timeout=timeout)


class ChannelHealth:
    """Track consecutive failures per channel and cool failing ones down."""

    COOLDOWN_AFTER = 2
    COOLDOWN_SECONDS = 10 * 60

    def __init__(self) -> None:
        self._fails: dict[str, int] = {}
        self._blocked_until: dict[str, float] = {}

    def usable(self, name: str) -> bool:
        until = self._blocked_until.get(name)
        if until is None:
            return True
        if time.time() >= until:
            # 冷却期满就清零失败计数：给通道一次全新机会。
            # 不清零的话，上游恢复后的第一次失败会立刻重新冷却 10 分钟。
            self._fails.pop(name, None)
            self._blocked_until.pop(name, None)
            return True
        return False

    def record_success(self, name: str) -> None:
        self._fails.pop(name, None)
        self._blocked_until.pop(name, None)

    def record_failure(self, name: str) -> None:
        fails = self._fails.get(name, 0) + 1
        self._fails[name] = fails
        if fails >= self.COOLDOWN_AFTER:
            self._blocked_until[name] = time.time() + self.COOLDOWN_SECONDS

    def reset(self, name: str | None = None) -> None:
        if name is None:
            self._fails.clear()
            self._blocked_until.clear()
        else:
            self._fails.pop(name, None)
            self._blocked_until.pop(name, None)

    def snapshot(self) -> dict[str, dict[str, Any]]:
        now = time.time()
        return {
            name: {"fails": fails, "blocked": max(0, int(self._blocked_until.get(name, 0) - now))}
            for name, fails in self._fails.items()
            if fails or self._blocked_until.get(name, 0) > now
        }


@dataclass
class ChannelContext:
    """Everything a channel resolver needs from the player."""

    request: RequestFn
    api_base: str = ""
    card_key: str = ""
    keyword: str = ""
    proxy: str | None = None
    timeout: float = 10.0
    zddyr_token: str = ""
    zddyr_token_at: float = 0.0
    health: ChannelHealth = field(default_factory=ChannelHealth)
    # Optional LX JavaScript runtime hook.  Native channels leave these empty;
    # the runtime channel calls the owning LxMusic adapter through this hook.
    runtime: Callable[..., Awaitable[str | None]] | None = None
    runtime_music_info: dict[str, Any] | None = None


# ---------- channel resolvers ----------
# 每个解析器签名统一：(ctx, platform, quality, ids) -> 播放地址或 None。
# 失败可以抛异常，由调用方按失败计数进入冷却。


async def resolve_toside(ctx: ChannelContext, platform: str, quality: str, ids: dict) -> str | None:
    """六只不YP/toside 网关：现有订阅与旧内置音源使用的协议。"""
    if not ctx.api_base:
        return None
    query: dict[str, Any] = {
        "source": platform,
        "platform": platform,
        "songId": ids.get("songId", ""),
        "songmid": ids.get("songmid", ""),
        "hash": ids.get("hash", ""),
        "rid": ids.get("rid", ""),
        "quality": quality,
        "key": ctx.card_key,
    }
    if ids.get("albumId"):
        query["albumId"] = ids["albumId"]
    if ids.get("albumAudioId"):
        query["albumAudioId"] = ids["albumAudioId"]
    if ids.get("copyrightId"):
        query["copyrightId"] = ids["copyrightId"]
    if ids.get("duration"):
        query["duration"] = ids["duration"]
    headers = {
        "User-Agent": "lx-music-request/1.0.0",
        "Accept": "application/json",
    }
    if ctx.card_key:
        card = ctx.card_key
        headers["X-Card-Key"] = card if card.isascii() else f"utf8:{quote(card, safe='')}"
    result = await _get(
        ctx.request,
        f"{ctx.api_base.rstrip('/')}/api/music/url?{urlencode({k: v for k, v in query.items() if v not in ('', None)})}",
        headers=headers,
        timeout=ctx.timeout,
    )
    return _first_url(result)


async def resolve_gd(ctx: ChannelContext, platform: str, quality: str, ids: dict) -> str | None:
    """GDStudio 聚合 API（星海主接口）。"""
    source = GD_SOURCE.get(platform)
    song_id = platform_id(platform, ids)
    if not source or not song_id:
        return None
    br = {"128k": "128", "320k": "320", "flac": "740", "flac24bit": "999"}.get(quality)
    if not br:
        return None
    query = urlencode({"types": "url", "source": source, "id": song_id, "br": br})
    result = await _get(ctx.request, f"https://music-api.gdstudio.xyz/api.php?{query}", timeout=max(ctx.timeout, 15.0))
    return _first_url(result)


async def resolve_zddyr(ctx: ChannelContext, platform: str, quality: str, ids: dict) -> str | None:
    """星海自建 API：需要服务器签发的 xh3. 令牌，令牌缓存 1 小时。"""
    token = await _zddyr_token(ctx)
    if not token:
        return None
    song_id = platform_id(platform, ids)
    if not song_id:
        return None
    quality_name = "hires" if quality == "flac24bit" else quality
    query: dict[str, Any] = {
        "source": platform,
        "songmid": song_id,
        "quality": quality_name,
    }
    if platform == "kg":
        query["mainHash"] = song_id
    headers = {
        "User-Agent": "lx-music",
        "X-Client": "XinghaiMusicSource/v3.2.22 (Android)",
        "X-Token": token,
    }
    last_error: Exception | None = None
    for host in ZDDYR_HOSTS:
        try:
            result = await _get(ctx.request, f"{host}/lx/api/?{urlencode(query)}", headers=headers, timeout=ctx.timeout)
        except Exception as exc:  # noqa: BLE001 - 单主机失败换下一个域名
            last_error = exc
            continue
        url = _first_url(result)
        if url:
            return url
    if last_error:
        raise last_error
    return None


async def _zddyr_token(ctx: ChannelContext) -> str:
    if ctx.zddyr_token and time.time() - ctx.zddyr_token_at < 3600:
        return ctx.zddyr_token
    device_id = f"astrbot-lx-{base64.b32encode(str(time.time()).encode()).decode()[:12].lower()}"
    headers = {"User-Agent": "lx-music", "X-Client": "XinghaiMusicSource/v3.2.22 (Android)"}
    for host in ZDDYR_HOSTS:
        try:
            result = await _get(ctx.request, f"{host}/lx/api/token.php?device_id={quote(device_id, safe='')}", headers=headers, timeout=8.0)
        except Exception:
            continue
        token = None
        if isinstance(result, dict):
            token = result.get("token") or _pick(result, "data.token")
        elif isinstance(result, str) and (result.startswith("xh3.") or len(result.strip()) > 8):
            token = result.strip().strip('"')
        if token:
            ctx.zddyr_token = str(token)
            ctx.zddyr_token_at = time.time()
            return ctx.zddyr_token
    return ""


async def resolve_haitang_resolve(ctx: ChannelContext, platform: str, quality: str, ids: dict) -> str | None:
    """海棠（云记）resolve-url：POST JSON，level 用 standard/exhigh 风格。"""
    song_id = platform_id(platform, ids)
    if not song_id:
        return None
    body = {"source": platform, "rid": song_id, "level": LEVEL_MAP.get(quality, quality)}
    headers = {"User-Agent": "Mozilla/5.0"}
    last_error: Exception | None = None
    for host in HAITANG_RESOLVE_HOSTS:
        try:
            result = await _post_json(ctx.request, f"{host}/music/resolve-url", body, headers=headers, timeout=ctx.timeout)
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            continue
        url = _first_url(_pick(result, "data") if isinstance(result, dict) else result)
        if url:
            return url
    if last_error:
        raise last_error
    return None


async def resolve_haitang_php(ctx: ChannelContext, platform: str, quality: str, ids: dict) -> str | None:
    """长青模板接口：GET 直链，level 用 standard/exhigh 风格。"""
    template = HAITANG_PHP_TEMPLATES.get(platform)
    song_id = platform_id(platform, ids)
    if not template or not song_id:
        return None
    url = template.replace("{id}", quote(song_id, safe="")).replace("{level}", LEVEL_MAP.get(quality, quality))
    result = await _get(ctx.request, url, timeout=ctx.timeout)
    return _first_url(result)


async def resolve_nianxin(ctx: ChannelContext, platform: str, quality: str, ids: dict) -> str | None:
    """念心模板接口：GET 直链，level 用原始档位名。"""
    song_id = platform_id(platform, ids)
    if not song_id:
        return None
    last_error: Exception | None = None
    for base in NIANXIN_TEMPLATES.get(platform, ()):
        url = f"{base}?id={quote(song_id, safe='')}&level={quality}&type=mp3"
        try:
            result = await _get(ctx.request, url, timeout=ctx.timeout)
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            continue
        found = _first_url(result)
        if found:
            return found
    if last_error:
        raise last_error
    return None


async def resolve_suyin(ctx: ChannelContext, platform: str, quality: str, ids: dict) -> str | None:
    """溯音（oiapi.net）：QQ 用 songmid、网易用 id、酷我用关键词搜索。"""
    br = OIAPI_BR.get(quality)
    if not br:
        return None
    if platform == "tx":
        song_id = platform_id("tx", ids)
        if not song_id:
            return None
        url = f"https://oiapi.net/api/QQ_Music?key={OIAPI_KEY}&type=json&br={br}&n=1&songmid={quote(song_id, safe='')}"
        result = await _get(ctx.request, url, timeout=ctx.timeout)
        return _first_url(_pick(result, "data") if isinstance(result, dict) else result)
    if platform == "wy":
        song_id = platform_id("wy", ids)
        if not song_id:
            return None
        url = f"https://oiapi.net/api/Music_163?id={quote(song_id, safe='')}&br={br}"
        result = await _get(ctx.request, url, timeout=ctx.timeout)
        return _first_url(_pick(result, "data") if isinstance(result, dict) else result)
    if platform == "kw":
        keyword = (ctx.keyword or "").strip()
        if not keyword:
            return None
        url = f"https://oiapi.net/api/Kuwo?msg={quote(keyword, safe='')}&n=1&br={br}"
        result = await _get(ctx.request, url, timeout=ctx.timeout)
        return _first_url(_pick(result, "data") if isinstance(result, dict) else result)
    return None


async def resolve_kuwo_mobi(ctx: ChannelContext, platform: str, quality: str, ids: dict) -> str | None:
    """酷我车机接口：convert_url_with_sign。"""
    if platform != "kw":
        return None
    rid = platform_id("kw", ids)
    if not rid:
        return None
    br = KUWO_MOBI_BR.get(quality)
    if not br:
        return None
    url = (
        "https://nmobi.kuwo.cn/mobi.s?f=web&user=0"
        "&source=kwplayerhd_ar_1.1.4.5_tianbao_T1A_qirui.apk"
        f"&type=convert_url_with_sign&rid={quote(rid, safe='')}&br={br}"
    )
    result = await _get(ctx.request, url, headers={"User-Agent": UA_MOBILE}, timeout=ctx.timeout)
    return _first_url(_pick(result, "data") if isinstance(result, dict) else result)


async def resolve_tang(ctx: ChannelContext, platform: str, quality: str, ids: dict) -> str | None:
    """棠 API：QQ音乐直解。"""
    if platform != "tx":
        return None
    song_id = platform_id("tx", ids)
    if not song_id:
        return None
    result = await _get(ctx.request, f"https://tang.api.s01s.cn/music_open_api.php?mid={quote(song_id, safe='')}", timeout=ctx.timeout)
    field = TANG_FIELD.get(quality)
    for key in (field, "song_play_url_pq", "song_play_url_sq", "song_play_url_hq", "song_play_url_standard", "song_play_url"):
        value = result.get(key) if isinstance(result, dict) else None
        if isinstance(value, str) and value.startswith(("http://", "https://")):
            return value.strip()
    return None


async def resolve_huibq(ctx: ChannelContext, platform: str, quality: str, ids: dict) -> str | None:
    """Huibq onrender 网关：128k/320k。"""
    if quality not in ("128k", "320k"):
        return None
    song_id = platform_id(platform, ids)
    if not song_id:
        return None
    result = await _get(
        ctx.request,
        f"https://lxmusicapi.onrender.com/url/{platform}/{quote(song_id, safe='')}/{quality}",
        headers={"Accept": "application/json", "X-Request-Key": "share-v3"},
        timeout=max(ctx.timeout, 20.0),
    )
    if isinstance(result, dict) and result.get("code") == 0:
        url = result.get("url")
        return url if isinstance(url, str) and url.startswith(("http://", "https://")) else None
    return _first_url(result)


async def resolve_vkeys(ctx: ChannelContext, platform: str, quality: str, ids: dict) -> str | None:
    """落月 API：QQ音乐（api.vkeys.cn）。"""
    if platform != "tx":
        return None
    quality_value = VKEYS_QUALITY.get(quality)
    song_id = platform_id("tx", ids)
    if not quality_value or not song_id:
        return None
    result = await _get(
        ctx.request,
        f"https://api.vkeys.cn/v2/music/tencent/geturl?mid={quote(song_id, safe='')}&quality={quality_value}",
        timeout=ctx.timeout,
    )
    if isinstance(result, dict) and result.get("code") not in (200, "200"):
        return None
    return _first_url(_pick(result, "data") if isinstance(result, dict) else result)


async def resolve_chksz(ctx: ChannelContext, platform: str, quality: str, ids: dict) -> str | None:
    """ChKsZ 聚合 API：163_music / qq_music。"""
    path = CHKSZ_PATHS.get(platform)
    song_id = platform_id(platform, ids)
    if not path or not song_id:
        return None
    level = CHKSZ_LEVEL_MAP.get(quality)
    if not level:
        return None
    url = f"https://api.chksz.top/api/{path}{quote(song_id, safe='')}&level={level}"
    result = await _get(
        ctx.request,
        url,
        headers={"Referer": "https://cp.chksz.top/", "User-Agent": "Mozilla/5.0"},
        timeout=ctx.timeout,
    )
    if isinstance(result, dict) and result.get("code") not in (200, "200"):
        return None
    return _first_url(_pick(result, "data") if isinstance(result, dict) else result)


async def resolve_sayqz(ctx: ChannelContext, platform: str, quality: str, ids: dict) -> str | None:
    """溯音备份 / 幻音主接口（music-dl.sayqz.com）。"""
    source = GD_SOURCE.get(platform)
    song_id = platform_id(platform, ids)
    if not source or not song_id:
        return None
    url = f"https://music-dl.sayqz.com/api/?source={source}&id={quote(song_id, safe='')}&type=url&br={quality}"
    result = await _get(ctx.request, url, timeout=ctx.timeout)
    return _first_url(result)


async def resolve_wwwweb(ctx: ChannelContext, platform: str, quality: str, ids: dict) -> str | None:
    """wwwweb 聚合接口：POST JSON {source, musicId, quality}。"""
    if platform not in ("wy", "tx", "kg", "kw"):
        return None
    song_id = platform_id(platform, ids)
    if not song_id:
        return None
    result = await _post_json(
        ctx.request,
        "https://c.wwwweb.top/music/url",
        {"source": platform, "musicId": song_id, "quality": quality},
        headers={"User-Agent": "lx-music-mobile/2.0.0"},
        timeout=ctx.timeout,
    )
    return _first_url(result)


async def resolve_xunhuisi(ctx: ChannelContext, platform: str, quality: str, ids: dict) -> str | None:
    """迅辉 QQ 专用接口。"""
    if platform != "tx":
        return None
    song_id = platform_id("tx", ids)
    if not song_id:
        return None
    result = await _get(
        ctx.request,
        f"https://api.xunhuisi.store/API/QQMusic/Song.php?mid={quote(song_id, safe='')}&type=json",
        timeout=ctx.timeout,
    )
    if isinstance(result, dict) and result.get("code") not in (200, "200"):
        return None
    url = result.get("music_url") if isinstance(result, dict) else None
    return url if isinstance(url, str) and url.startswith(("http://", "https://")) else None


async def resolve_lzm(ctx: ChannelContext, platform: str, quality: str, ids: dict) -> str | None:
    """lzmhhh QQ 接口：表单 POST。"""
    if platform != "tx":
        return None
    song_id = platform_id("tx", ids)
    if not song_id:
        return None
    result = await _post_form(
        ctx.request,
        "https://music.lzmhhh.com/api/music/url",
        {"id": song_id, "type": "qq"},
        referer="https://music.lzmhhh.com/",
        timeout=ctx.timeout,
    )
    return _first_url(_pick(result, "data") if isinstance(result, dict) else result)


async def _netease_level_channel(ctx: ChannelContext, platform: str, quality: str, ids: dict, base: str) -> str | None:
    """轻量音源系的网易通用模板（yutang/kangqi/qjqq）。"""
    if platform != "wy":
        return None
    song_id = platform_id("wy", ids)
    if not song_id:
        return None
    level = LEVEL_MAP.get(quality)
    if not level:
        return None
    body = {"url": song_id, "level": level, "type": "json"}
    if base.endswith("Song_V1") and "metings" in base:
        result = await _post_form(ctx.request, base, body, referer=base, timeout=ctx.timeout)
    else:
        result = await _post_form(ctx.request, base, body, referer=f"{base.rsplit('/', 1)[0]}/", timeout=ctx.timeout)
    return _first_url(_pick(result, "data") if isinstance(result, dict) else result)


async def resolve_yutang(ctx: ChannelContext, platform: str, quality: str, ids: dict) -> str | None:
    if platform != "wy":
        return None
    song_id = platform_id("wy", ids)
    level = LEVEL_MAP.get(quality)
    if not song_id or not level:
        return None
    result = await _get(
        ctx.request,
        f"https://api.yutangxiaowu.cn/api/music/Song_V1?url={quote(song_id, safe='')}&level={level}&type=json",
        timeout=ctx.timeout,
    )
    return _first_url(_pick(result, "data") if isinstance(result, dict) else result)


async def resolve_kangqi(ctx: ChannelContext, platform: str, quality: str, ids: dict) -> str | None:
    return await _netease_level_channel(ctx, platform, quality, ids, "https://ncm.kangqiovo.com/Song_V1")


async def resolve_qjqq(ctx: ChannelContext, platform: str, quality: str, ids: dict) -> str | None:
    return await _netease_level_channel(ctx, platform, quality, ids, "https://metings.qjqq.cn/Song_V1")


async def resolve_xcvts_migu(ctx: ChannelContext, platform: str, quality: str, ids: dict) -> str | None:
    """小陈接口：咪咕搜索式解析（按歌名搜，ID 无关）。"""
    if platform != "mg":
        return None
    keyword = (ctx.keyword or "").strip()
    if not keyword:
        return None
    result = await _get(
        ctx.request,
        f"https://api.xcvts.cn/api/music/migu?gm={quote(keyword, safe='')}&n=1&num=1&type=json",
        timeout=ctx.timeout,
    )
    if isinstance(result, dict) and result.get("code") != 200:
        return None
    url = result.get("music_url") if isinstance(result, dict) else None
    return url if isinstance(url, str) and url.startswith(("http://", "https://")) else None


async def resolve_netease_free(ctx: ChannelContext, platform: str, quality: str, ids: dict) -> str | None:
    """网易官方免费外链，仅 128k，兜底用。"""
    if platform != "wy" or quality != "128k":
        return None
    song_id = platform_id("wy", ids)
    if not song_id:
        return None
    return f"https://music.163.com/song/media/outer/url?id={quote(song_id, safe='')}.mp3"


async def resolve_lx_runtime(
    ctx: ChannelContext, platform: str, quality: str, ids: dict
) -> str | None:
    """Call an LX JavaScript source through the owning adapter's runtime hook."""
    if ctx.runtime is None:
        return None
    return await ctx.runtime(
        platform,
        quality,
        dict(ids),
        dict(ctx.runtime_music_info or {}),
    )


RESOLVERS: dict[str, Callable[[ChannelContext, str, str, dict], Awaitable[str | None]]] = {
    "toside": resolve_toside,
    "gd": resolve_gd,
    "zddyr": resolve_zddyr,
    "haitang_resolve": resolve_haitang_resolve,
    "haitang_php": resolve_haitang_php,
    "nianxin": resolve_nianxin,
    "suyin": resolve_suyin,
    "kuwo_mobi": resolve_kuwo_mobi,
    "tang": resolve_tang,
    "huibq": resolve_huibq,
    "vkeys": resolve_vkeys,
    "chksz": resolve_chksz,
    "sayqz": resolve_sayqz,
    "wwwweb": resolve_wwwweb,
    "xunhuisi": resolve_xunhuisi,
    "lzm": resolve_lzm,
    "yutang": resolve_yutang,
    "kangqi": resolve_kangqi,
    "qjqq": resolve_qjqq,
    "xcvts_migu": resolve_xcvts_migu,
    "netease_free": resolve_netease_free,
    "lx_runtime": resolve_lx_runtime,
}


def channel_supports(name: str, platform: str, quality: str) -> bool:
    """Whether a channel claims support for a platform/quality combo."""
    if name not in RESOLVERS:
        return False
    table = CHANNEL_SUPPORT.get(name)
    if table is None:  # toside：跟随音源自身声明
        return True
    return quality in table.get(platform, ())


def channels_for(platform: str, quality: str, channels: list[str]) -> list[str]:
    """Filter and order the channels that can serve a platform/quality."""
    return [name for name in channels if channel_supports(name, platform, quality)]


def profile_qualities(channels: list[str], platform: str, limits: tuple[str, ...]) -> list[str]:
    """Union of qualities a profile can deliver on a platform, high to low."""
    from .quality import QUALITY_ORDER

    found = {
        quality
        for name in channels
        for quality in CHANNEL_SUPPORT.get(name, {}).get(platform, ())
        if quality in limits
    }
    return [quality for quality in QUALITY_ORDER if quality in found]


__all__ = [
    "ChannelContext",
    "ChannelHealth",
    "CHANNEL_SUPPORT",
    "RESOLVERS",
    "channel_supports",
    "channels_for",
    "profile_qualities",
    "platform_id",
]
