"""解析通道与可用性探测的离线用例。"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.lx_channels import (
    RESOLVERS,
    ChannelContext,
    ChannelHealth,
    channel_supports,
    channels_for,
    profile_qualities,
)
from core.model import Song
from core.platform.lx import LxMusic
from core.source_probe import SourceProbe


class FakeResponse:
    """按 URL 前缀返回预设响应的请求桩。"""

    def __init__(self, routes: dict[str, object], calls: list[str] | None = None):
        self.routes = routes
        self.calls = calls if calls is not None else []

    async def __call__(self, url, method="GET", data=None, headers=None, timeout=10.0, **kwargs):
        self.calls.append(str(url))
        for prefix, payload in self.routes.items():
            if str(url).startswith(prefix):
                if isinstance(payload, str):
                    try:
                        return json.loads(payload)
                    except ValueError:
                        return payload
                return payload
        raise AssertionError(f"unexpected url: {url}")


def _ctx(request, **overrides) -> ChannelContext:
    return ChannelContext(
        request=request,
        api_base="https://gw.example.com",
        card_key="CARD-KEY",
        keyword="晴天 周杰伦",
        **overrides,
    )


# ---------- 通道支持矩阵 ----------


def test_channel_support_matrix():
    assert channel_supports("gd", "wy", "flac24bit")
    assert not channel_supports("gd", "qs", "128k")
    assert channel_supports("kuwo_mobi", "kw", "flac")
    assert not channel_supports("kuwo_mobi", "wy", "flac")
    assert channel_supports("netease_free", "wy", "128k")
    assert not channel_supports("netease_free", "wy", "320k")
    assert channel_supports("toside", "qs", "128k")  # toside 跟随音源声明


def test_channels_for_filters_and_keeps_order():
    channels = ["gd", "haitang_php", "kuwo_mobi", "vkeys"]
    assert channels_for("tx", "320k", channels) == ["gd", "haitang_php", "vkeys"]
    assert channels_for("kw", "128k", channels) == ["gd", "haitang_php", "kuwo_mobi"]


def test_profile_qualities_union():
    channels = ["gd", "kuwo_mobi", "netease_free"]
    assert profile_qualities(channels, "wy", ("128k", "320k", "flac", "flac24bit")) == [
        "flac24bit",
        "flac",
        "320k",
        "128k",
    ]
    assert profile_qualities(channels, "kw", ("128k", "320k", "flac", "flac24bit")) == [
        "flac24bit",
        "flac",
        "320k",
        "128k",
    ]


# ---------- 各通道解析 ----------


@pytest.mark.asyncio
async def test_resolve_gd_builds_url_and_reads_json():
    request = FakeResponse(
        {
            "https://music-api.gdstudio.xyz/api.php": {"url": "https://cdn.example.com/a.flac", "br": 740},
        }
    )
    ids = {"songId": "186016", "songmid": ""}
    url = await RESOLVERS["gd"](_ctx(request), "wy", "flac", ids)

    assert url == "https://cdn.example.com/a.flac"
    assert "types=url" in request.calls[0]
    assert "source=netease" in request.calls[0]
    assert "id=186016" in request.calls[0]
    assert "br=740" in request.calls[0]


@pytest.mark.asyncio
async def test_resolve_gd_reads_plain_text_url():
    request = FakeResponse({"https://music-api.gdstudio.xyz/api.php": "https://cdn.example.com/a.mp3"})
    url = await RESOLVERS["gd"](_ctx(request), "wy", "128k", {"songId": "1"})
    assert url == "https://cdn.example.com/a.mp3"


@pytest.mark.asyncio
async def test_resolve_toside_sends_service_query():
    request = FakeResponse({"https://gw.example.com": {"code": 200, "url": "https://cdn.example.com/h.m4a"}})
    url = await RESOLVERS["toside"](_ctx(request), "tx", "320k", {"songmid": "0039MnYb0qxYhV", "songId": "99"})

    assert url == "https://cdn.example.com/h.m4a"
    call = request.calls[0]
    assert call.startswith("https://gw.example.com/api/music/url?")
    assert "source=tx" in call
    assert "songmid=0039MnYb0qxYhV" in call
    assert "quality=320k" in call
    assert "key=CARD-KEY" in call


@pytest.mark.asyncio
async def test_resolve_huibq_requires_code_zero():
    request = FakeResponse({"https://lxmusicapi.onrender.com": {"code": 0, "url": "https://cdn.example.com/q.mp3"}})
    url = await RESOLVERS["huibq"](_ctx(request), "wy", "320k", {"songId": "186016"})
    assert url == "https://cdn.example.com/q.mp3"
    assert "/url/wy/186016/320k" in request.calls[0]

    blocked = FakeResponse({"https://lxmusicapi.onrender.com": {"code": 5, "msg": "too many requests"}})
    assert await RESOLVERS["huibq"](_ctx(blocked), "wy", "320k", {"songId": "186016"}) is None


@pytest.mark.asyncio
async def test_resolve_vkeys_rejects_error_code():
    request = FakeResponse(
        {"https://api.vkeys.cn": {"code": 503, "message": "系统运行错误", "data": []}}
    )
    assert await RESOLVERS["vkeys"](_ctx(request), "tx", "320k", {"songmid": "0039MnYb0qxYhV"}) is None


@pytest.mark.asyncio
async def test_resolve_netease_free_link():
    url = await RESOLVERS["netease_free"](_ctx(FakeResponse({})), "wy", "128k", {"songId": "186016"})
    assert url == "https://music.163.com/song/media/outer/url?id=186016.mp3"

    assert await RESOLVERS["netease_free"](_ctx(FakeResponse({})), "wy", "flac", {"songId": "186016"}) is None


@pytest.mark.asyncio
async def test_resolve_haitang_php_uses_level_map():
    request = FakeResponse({"https://yinyue.haitangw.net": "https://cdn.example.com/d.mp3"})
    url = await RESOLVERS["haitang_php"](_ctx(request), "wy", "320k", {"songId": "186016"})
    assert url == "https://cdn.example.com/d.mp3"
    assert "level=exhigh" in request.calls[0]


# ---------- 通道健康与冷却 ----------


def test_channel_health_cooldown():
    health = ChannelHealth()
    assert health.usable("gd")
    health.record_failure("gd")
    assert health.usable("gd")  # 一次失败不冷却
    health.record_failure("gd")
    assert not health.usable("gd")  # 连续两次进入冷却

    health.record_success("gd")
    assert health.usable("gd")
    snapshot = health.snapshot()
    assert snapshot == {}


def test_channel_health_reset():
    health = ChannelHealth()
    health.record_failure("gd")
    health.record_failure("gd")
    health.reset("gd")
    assert health.usable("gd")


# ---------- 内置音源 profile 加载 ----------


def _lx_config(tmp_path: Path, builtin: str) -> SimpleNamespace:
    return SimpleNamespace(
        players=SimpleNamespace(
            lx=SimpleNamespace(
                enable=True,
                priority=1,
                quality="flac",
                cookies="",
                proxy="",
                base_url="",
                api_token="",
                subscription_url="",
                builtin_source=builtin,
                trigger_words=[],
                default_sub_source="auto",
            )
        ),
        platforms=[],
        temp_dir=tmp_path,
        data_dir=tmp_path,
    )


MERGED_CHANNELS = [
    "gd",
    "sayqz",
    "suyin",
    "haitang_php",
    "nianxin",
    "kuwo_mobi",
    "zddyr",
    "chksz",
    "vkeys",
    "haitang_resolve",
    "toside",
    "tang",
    "wwwweb",
    "xunhuisi",
    "lzm",
    "yutang",
    "kangqi",
    "qjqq",
    "netease_free",
    "huibq",
]


def test_builtin_channel_profile_loads(tmp_path: Path):
    """整合后的聚合音源合并全部公共解析通道并去重。"""
    player = LxMusic(_lx_config(tmp_path, "aggregate"))
    source = player._load_builtin()

    assert source["origin"] == "builtin"
    assert source["name"] == "聚合音源"
    assert source["channels"] == MERGED_CHANNELS
    assert len(source["channels"]) == len(set(source["channels"])) == 20
    assert source["api_base"] == ""
    assert list(source["qualities"]["wy"]) == ["flac24bit", "flac", "320k", "128k"]
    assert list(source["qualities"]["kw"]) == ["flac24bit", "flac", "320k", "128k"]
    assert list(source["qualities"]["mg"]) == ["flac24bit", "flac", "320k", "128k"]


@pytest.mark.parametrize(
    "legacy",
    ["qdy", "xinghai", "feichangdao", "xinglan", "jiexiang", "qingliang", "huibq"],
)
def test_legacy_aggregate_ids_alias_to_unified_source(tmp_path: Path, legacy: str):
    """旧版分散聚合音源 ID 仍可解析，并统一指向「聚合音源」。"""
    player = LxMusic(_lx_config(tmp_path, legacy))
    source = player._load_builtin()

    assert source is not None
    assert source["name"] == "聚合音源"
    assert source["channels"] == MERGED_CHANNELS


def test_builtin_legacy_profile_keeps_toside(tmp_path: Path):
    player = LxMusic(_lx_config(tmp_path, "hyw_1_3_1"))
    source = player._load_builtin()

    assert source["channels"] == ["toside"]
    assert source["api_base"] == "https://23.254.145.153"


def test_builtin_unknown_profile_returns_none(tmp_path: Path):
    player = LxMusic(_lx_config(tmp_path, "does_not_exist"))
    assert player._load_builtin() is None


@pytest.mark.asyncio
async def test_resolution_walks_channels_in_order(tmp_path: Path):
    """解析按通道顺序尝试：第一条失败/不支持时落到下一条。"""
    player = LxMusic(_lx_config(tmp_path, "qingliang"))
    player._subscription = {
        "api_base": "",
        "card_key": "",
        "platforms": ("wy", "tx", "kg", "kw"),
        "qualities": {"wy": ["128k", "320k", "flac"]},
        "channels": ["gd", "yutang"],
        "name": "轻量音源",
        "origin": "builtin",
    }
    player._subscription_checked_at = time.time()  # 冻结缓存，避免被刷新成真实配置
    song = Song(
        id="186016",
        source="lx",
        name="晴天",
        artists="周杰伦",
        source_params={"platform": "wy", "songId": "186016"},
    )

    calls: list[str] = []

    async def fake_gd(ctx, platform, quality, ids):
        calls.append(f"gd:{platform}:{quality}")
        return f"https://cdn.example.com/{platform}-{quality}.flac"

    async def fail_yutang(ctx, platform, quality, ids):
        calls.append(f"yutang:{platform}:{quality}")
        return None

    import core.lx_channels as channels_module

    original = (channels_module.RESOLVERS["gd"], channels_module.RESOLVERS["yutang"])
    channels_module.RESOLVERS["gd"] = fake_gd
    channels_module.RESOLVERS["yutang"] = fail_yutang
    try:
        url = await player._resolve_audio_url(song, dict(song.source_params), "320k")
    finally:
        channels_module.RESOLVERS["gd"], channels_module.RESOLVERS["yutang"] = original

    assert url == "https://cdn.example.com/wy-320k.flac"
    assert calls == ["gd:wy:320k"]


@pytest.mark.asyncio
async def test_resolution_falls_back_after_failure(tmp_path: Path):
    """第一条通道失败后继续走下一条，成功后记录健康状态。"""
    player = LxMusic(_lx_config(tmp_path, "qingliang"))
    player._subscription = {
        "api_base": "",
        "card_key": "",
        "platforms": ("wy", "tx", "kg", "kw"),
        "qualities": {"wy": ["128k", "320k", "flac"]},
        "channels": ["gd", "yutang"],
        "name": "轻量音源",
        "origin": "builtin",
    }
    player._subscription_checked_at = time.time()  # 冻结缓存，避免被刷新成真实配置
    song = Song(
        id="186016",
        source="lx",
        name="晴天",
        artists="周杰伦",
        source_params={"platform": "wy", "songId": "186016"},
    )

    import core.lx_channels as channels_module

    attempts: list[str] = []

    async def fail_gd(ctx, platform, quality, ids):
        attempts.append(f"gd:{platform}:{quality}")
        return None

    async def ok_yutang(ctx, platform, quality, ids):
        attempts.append(f"yutang:{platform}:{quality}")
        return f"https://cdn.example.com/{quality}.mp3"

    original = (channels_module.RESOLVERS["gd"], channels_module.RESOLVERS["yutang"])
    channels_module.RESOLVERS["gd"] = fail_gd
    channels_module.RESOLVERS["yutang"] = ok_yutang
    try:
        url = await player._resolve_audio_url(song, dict(song.source_params), "320k")
    finally:
        channels_module.RESOLVERS["gd"], channels_module.RESOLVERS["yutang"] = original

    assert url == "https://cdn.example.com/320k.mp3"
    assert attempts == ["gd:wy:320k", "yutang:wy:320k"]
    # gd 静默失败一次：连续两次才冷却
    assert player._channel_health.snapshot() == {"gd": {"fails": 1, "blocked": 0}}


@pytest.mark.asyncio
async def test_resolution_cooldown_skips_broken_channel(tmp_path: Path):
    """通道连续失败进入冷却后，下一次解析直接跳过它。"""
    player = LxMusic(_lx_config(tmp_path, "qingliang"))
    player._subscription = {
        "api_base": "",
        "card_key": "",
        "platforms": ("wy", "tx", "kg", "kw"),
        "qualities": {"wy": ["128k"]},
        "channels": ["gd", "netease_free"],
        "name": "轻量音源",
        "origin": "builtin",
    }
    player._subscription_checked_at = time.time()  # 冻结缓存，避免被刷新成真实配置
    song = Song(id="1", source="lx", name="t", artists="a", source_params={"platform": "wy", "songId": "1"})

    import core.lx_channels as channels_module

    async def fail_gd(ctx, platform, quality, ids):
        return None

    async def free(ctx, platform, quality, ids):
        return f"https://music.163.com/song/media/outer/url?id={ids['songId']}.mp3"

    player._channel_health.record_failure("gd")
    player._channel_health.record_failure("gd")  # 已达冷却阈值
    assert not player._channel_health.usable("gd")

    original = (channels_module.RESOLVERS["gd"], channels_module.RESOLVERS["netease_free"])
    channels_module.RESOLVERS["gd"] = fail_gd
    channels_module.RESOLVERS["netease_free"] = free

    gd_hit: list[bool] = []

    async def counting_gd(ctx, platform, quality, ids):
        gd_hit.append(True)
        return None

    channels_module.RESOLVERS["gd"] = counting_gd
    try:
        url = await player._resolve_audio_url(song, dict(song.source_params), "128k")
    finally:
        channels_module.RESOLVERS["gd"], channels_module.RESOLVERS["netease_free"] = original

    assert url and "outer/url" in url
    assert gd_hit == []  # 还有可用通道时，冷却中的通道没有被打到


@pytest.mark.asyncio
async def test_resolution_forces_retry_when_all_channels_cooling(tmp_path: Path):
    """所有通道都在冷却时，解析仍会强制真试一次，不会干等冷却期。"""
    player = LxMusic(_lx_config(tmp_path, "qingliang"))
    player._subscription = {
        "api_base": "",
        "card_key": "",
        "platforms": ("wy",),
        "qualities": {"wy": ["128k"]},
        "channels": ["gd", "netease_free"],
        "name": "轻量音源",
        "origin": "builtin",
    }
    player._subscription_checked_at = time.time()
    song = Song(id="1", source="lx", name="t", artists="a", source_params={"platform": "wy", "songId": "1"})

    import core.lx_channels as channels_module

    async def fail(ctx, platform, quality, ids):
        return None

    original = (channels_module.RESOLVERS["gd"], channels_module.RESOLVERS["netease_free"])
    channels_module.RESOLVERS["gd"] = fail
    channels_module.RESOLVERS["netease_free"] = fail
    try:
        player._channel_health.record_failure("gd")
        player._channel_health.record_failure("gd")
        player._channel_health.record_failure("netease_free")
        player._channel_health.record_failure("netease_free")
        assert not player._channel_health.usable("gd")
        assert not player._channel_health.usable("netease_free")

        url = await player._resolve_audio_url(song, dict(song.source_params), "128k")
        assert url is None
        # 全冷却后第一次解析应当真试过通道（强制重试窗口被打开过一次）
        assert time.time() - player._forced_retry_at < 60
        # 节流期内再解析，不再重复强制尝试
        player._forced_retry_at = time.time()  # 刚强制过
        calls_before = player._forced_retry_at
        await player._resolve_audio_url(song, dict(song.source_params), "128k")
        assert player._forced_retry_at == calls_before
    finally:
        channels_module.RESOLVERS["gd"], channels_module.RESOLVERS["netease_free"] = original


def test_channel_health_resets_counter_after_cooldown_expires():
    """冷却到期后失败计数清零：上游恢复后的一次失败不会立刻重新冷却。"""
    health = ChannelHealth()
    health.record_failure("gd")
    health.record_failure("gd")
    assert not health.usable("gd")
    # 把冷却时间戳拨到过去，模拟到期
    health._blocked_until["gd"] = time.time() - 1
    assert health.usable("gd")
    assert "gd" not in health._fails  # 计数已清零
    health.record_failure("gd")  # 上游恢复后偶发一次失败
    assert health.usable("gd")  # 不会再立刻冷却


# ---------- 订阅解析兼容性 ----------


def test_parse_subscription_accepts_api_url_huibq(tmp_path: Path):
    """Huibq 风格脚本：API_URL + X-Request-Key，要走 huibq 通道。"""
    player = LxMusic(_lx_config(tmp_path, "qdy"))
    script = """
    const API_URL = 'https://lxmusicapi.onrender.com'
    const API_KEY = 'share-v3'
    const MUSIC_QUALITY = JSON.parse('{"wy":["128k","320k"]}')
    fetch(`${API_URL}/url/${source}/${songId}/${quality}`, {headers: {'X-Request-Key': API_KEY}})
    """
    parsed = player._parse_subscription(script)

    assert parsed["api_base"] == "https://lxmusicapi.onrender.com"
    assert parsed["card_key"] == "share-v3"
    assert parsed["channels"] == ["huibq"]
    assert list(parsed["platforms"]) == ["wy"]


def test_parse_subscription_toside_still_default(tmp_path: Path):
    player = LxMusic(_lx_config(tmp_path, "qdy"))
    parsed = player._parse_subscription(
        "const API_BASE = 'https://x.test'\nconst CARD_KEY = 'K1'\n"
    )
    assert parsed["channels"] == ["toside"]
    assert parsed["card_key"] == "K1"


# ---------- 可用性探测 ----------


class FakePlayer:
    """探测模块用的最小播放器替身。"""

    SOURCE_BACKENDS = {"wy": ("netease",), "tx": ("qqmusic",)}
    QUALITY_LIMITS = {"wy": ("128k", "320k", "flac", "flac24bit"), "tx": ("128k", "320k")}
    supported_audio_qualities = ("128k", "320k", "flac", "flac24bit")

    def __init__(self, channels, songs_by_platform):
        self._channels = channels
        self._songs = songs_by_platform
        self.request_calls: list[str] = []

    async def _ensure_subscription(self):
        return {
            "name": "测试音源",
            "channels": self._channels,
            "platforms": ("wy", "tx"),
            "qualities": {
                "wy": ["128k", "320k", "flac", "flac24bit"],
                "tx": ["128k", "320k"],
            },
        }

    async def _search_sub_source(self, keyword, limit, sub_source):
        return self._songs.get(sub_source, [])

    def _song_params(self, song):
        return dict(song.source_params)

    def _api_base(self):
        return ""

    def _card_key(self):
        return ""

    def _request(self, url, **kwargs):
        raise AssertionError("FakePlayer 不应直接发请求")

    def _search_keyword(self, song):
        return f"{song.name} {song.artists}".strip()


def _probe_player(channels: list[str], routes: dict[str, object]) -> FakePlayer:
    request = FakeResponse(routes)
    songs = {
        "wy": [Song(id="186016", source="lx", name="晴天", artists="周杰伦", source_params={"platform": "wy", "songId": "186016"})],
        "tx": [Song(id="m1", source="lx", name="晴天", artists="周杰伦", source_params={"platform": "tx", "songmid": "0039MnYb0qxYhV"})],
    }
    player = FakePlayer(channels, songs)
    player.request_calls = request.calls
    player._request = request  # type: ignore[method-assign]
    return player


@pytest.mark.asyncio
async def test_probe_reports_quality_matrix(tmp_path: Path):
    """每档音质单独记录：哪条通道成功、耗时多少。"""
    import core.lx_channels as channels_module

    async def gd(ctx, platform, quality, ids):
        if quality == "flac24bit":
            return None  # 最高档不支持
        return f"https://cdn.example.com/{platform}/{quality}"

    original = channels_module.RESOLVERS["gd"]
    channels_module.RESOLVERS["gd"] = gd
    try:
        player = _probe_player(["gd", "netease_free"], {})
        probe = SourceProbe(tmp_path)
        result = await probe.run(player)
    finally:
        channels_module.RESOLVERS["gd"] = original

    assert result["ok"] is True
    wy = result["platforms"]["wy"]
    assert wy["ok"] is True
    assert wy["qualities"]["320k"]["ok"] is True
    assert wy["qualities"]["320k"]["channel"] == "gd"
    assert wy["qualities"]["flac24bit"]["ok"] is False
    assert wy["qualities"]["128k"]["ok"] is True
    # tx 只有 128k/320k，缺 flac/flac24bit 档位
    assert "flac" not in result["platforms"]["tx"]["qualities"]
    # 结果落盘，缓存可读
    cached = SourceProbe(tmp_path).cached()
    assert cached["source"] == "测试音源"
    assert "age" in cached


@pytest.mark.asyncio
async def test_probe_search_failure_marks_platform(tmp_path: Path):
    import core.lx_channels as channels_module

    async def gd(ctx, platform, quality, ids):
        return f"https://cdn.example.com/{platform}/{quality}"

    original = channels_module.RESOLVERS["gd"]
    channels_module.RESOLVERS["gd"] = gd
    try:
        player = _probe_player(["gd"], {})
        player._songs["tx"] = []
        result = await SourceProbe(tmp_path).run(player)
    finally:
        channels_module.RESOLVERS["gd"] = original

    assert result["platforms"]["tx"]["ok"] is False
    assert result["platforms"]["tx"]["reason"] == "搜索无结果"
    assert result["ok"] is True  # wy 仍然成功


@pytest.mark.asyncio
async def test_probe_no_channels_yields_all_fail(tmp_path: Path):
    import core.lx_channels as channels_module

    async def always_none(ctx, platform, quality, ids):
        return None

    original = channels_module.RESOLVERS["gd"]
    channels_module.RESOLVERS["gd"] = always_none
    try:
        player = _probe_player(["gd"], {})
        result = await SourceProbe(tmp_path).run(player)
    finally:
        channels_module.RESOLVERS["gd"] = original

    assert result["ok"] is False
    assert result["platforms"]["wy"]["ok"] is False


def test_probe_cache_missing(tmp_path: Path):
    assert SourceProbe(tmp_path).cached() is None


@pytest.mark.asyncio
async def test_auto_probe_uses_builtin_profile_endpoint_and_skips_lower_qualities(
    tmp_path: Path,
):
    """自动匹配应读取每个脚本自己的 endpoint/音质，并在找到可播档位后停止。"""
    player = _probe_player(
        ["toside"],
        {"https://profile.example": {"code": 200, "url": "https://cdn.example.com/audio.mp3"}},
    )
    profile = {
        "name": "legacy-profile",
        "channels": ["toside"],
        "platforms": ("wy",),
        "qualities": {"wy": ("320k", "128k")},
        "api_base": "https://profile.example",
        "card_key": "profile-card",
    }
    player.builtin_options = lambda: [
        {"id": "legacy-profile", "name": "legacy-profile", "platforms": ["wy"]}
    ]
    player._load_builtin = lambda source_id: profile if source_id == "legacy-profile" else None

    async def playable(_url):
        return True, ""

    player.probe_audio_url = playable
    result = await SourceProbe(tmp_path).run(player, source_id="auto")

    assert result["sources"]["legacy-profile"]["platforms"]["wy"]["qualities"]["320k"]["ok"]
    assert result["sources"]["legacy-profile"]["platforms"]["wy"]["qualities"]["128k"]["skipped"]
    assert any(
        call.startswith("https://profile.example/api/music/url?")
        and "key=profile-card" in call
        for call in player.request_calls
    )


# ---------- 内置音源切换与音质比较 ----------


def test_builtin_options_lists_all_profiles(tmp_path: Path):
    player = LxMusic(_lx_config(tmp_path, "qdy"))
    options = player.builtin_options()

    ids = {item["id"] for item in options}
    assert ids == {"qixuan_45d10645f1", "hyw_1_3_1", "aggregate"}
    assert "qdy" not in ids and "xinghai" not in ids
    active = [item for item in options if item["active"]]
    assert [item["id"] for item in active] == ["aggregate"]  # 旧 ID 映射到统一音源
    assert all(item.get("name") for item in options)
    names = {item["id"]: item["name"] for item in options}
    assert names["aggregate"] == "聚合音源"


def test_activate_builtin_switches_and_resets(tmp_path: Path):
    player = LxMusic(_lx_config(tmp_path, "qixuan_45d10645f1"))
    player._subscription = {"name": "缓存", "channels": ["gd"]}
    player._subscription_checked_at = time.time()

    player.activate_builtin("hyw_1_3_1")

    assert player.platform_cfg.builtin_source == "hyw_1_3_1"
    assert player._subscription is None


def test_activate_builtin_accepts_legacy_alias(tmp_path: Path):
    player = LxMusic(_lx_config(tmp_path, "qixuan_45d10645f1"))

    player.activate_builtin("qingliang")

    assert player.platform_cfg.builtin_source == "aggregate"


def test_activate_builtin_rejects_unknown(tmp_path: Path):
    player = LxMusic(_lx_config(tmp_path, "qdy"))
    try:
        player.activate_builtin("not_a_source")
    except ValueError:
        pass
    else:
        raise AssertionError("应当拒绝未知内置音源")


def test_quality_at_least_ordering():
    assert LxMusic._quality_at_least("flac", "320k") is True
    assert LxMusic._quality_at_least("320k", "flac") is False
    assert LxMusic._quality_at_least("128k", "128k") is True
    assert LxMusic._quality_at_least("flac24bit", "flac") is True


# ---------- 低音质请求不复用高音质链接 ----------


def _voice_player(tmp_path: Path) -> LxMusic:
    player = LxMusic(_lx_config(tmp_path, "qdy"))
    player._subscription = {"channels": ["gd"], "qualities": {}}

    async def no_subscription():
        return None

    player._ensure_subscription = no_subscription

    async def fake_candidates(song):
        yield song, {"platform": "wy"}

    player._playback_candidates = fake_candidates
    return player


@pytest.mark.asyncio
async def test_voice_quality_reresolves_instead_of_reusing_flac(tmp_path: Path, monkeypatch):
    """语音条要 128k、已解析是 flac 时应按 128k 重新解析，不能复用大文件链接。"""
    player = _voice_player(tmp_path)
    song = Song(
        id="1",
        name="晴天",
        audio_url="https://cdn.example.com/song.flac",
        quality="flac",
    )
    downloads: list[tuple[str, str | None]] = []

    async def fake_base_download(self, target, quality=None):
        downloads.append((target.audio_url, quality))
        return tmp_path / "voice.mp3"

    monkeypatch.setattr("core.platform.base.BaseMusicPlayer.download_audio", fake_base_download)

    async def fake_resolve(target, params, quality):
        return "https://cdn.example.com/song_128k.mp3" if quality == "128k" else None

    player._safe_resolve = fake_resolve

    path = await player.download_audio(song, quality="standard")

    assert path == tmp_path / "voice.mp3"
    assert downloads == [("https://cdn.example.com/song_128k.mp3", "128k")]
    assert song.quality == "128k"


@pytest.mark.asyncio
async def test_voice_falls_back_to_resolved_url_when_reresolve_fails(tmp_path: Path, monkeypatch):
    """低音质重解析全部失败时，退回已解析的高音质链接兜底，而不是直接失败。"""
    player = _voice_player(tmp_path)
    song = Song(
        id="1",
        name="晴天",
        audio_url="https://cdn.example.com/song.flac",
        quality="flac",
    )
    downloads: list[tuple[str, str | None]] = []

    async def fake_base_download(self, target, quality=None):
        downloads.append((target.audio_url, quality))
        return tmp_path / "voice.flac"

    monkeypatch.setattr("core.platform.base.BaseMusicPlayer.download_audio", fake_base_download)

    async def fake_resolve(target, params, quality):
        return None

    player._safe_resolve = fake_resolve

    path = await player.download_audio(song, quality="standard")

    assert path == tmp_path / "voice.flac"
    assert downloads == [("https://cdn.example.com/song.flac", "128k")]


# ---------- 智能选优（自动匹配） ----------


def test_pick_best_source_prefers_higher_quality():
    result = {
        "auto": True,
        "sources": {
            "a": {
                "platforms": {
                    "wy": {"qualities": {"flac": {"ok": True}, "320k": {"ok": True}, "128k": {"ok": True}}}
                }
            },
            "b": {
                "platforms": {
                    "wy": {"qualities": {"128k": {"ok": True}}}
                }
            },
        },
    }
    assert SourceProbe.pick_best_source(result) == "a"


def test_pick_best_source_breaks_tie_by_coverage():
    result = {
        "auto": True,
        "sources": {
            "a": {"platforms": {"wy": {"qualities": {"flac": {"ok": True}}}}},
            "b": {
                "platforms": {
                    "wy": {"qualities": {"flac": {"ok": True}}},
                    "tx": {"qualities": {"320k": {"ok": True}}},
                }
            },
        },
    }
    assert SourceProbe.pick_best_source(result) == "b"


def test_pick_best_source_returns_none_when_not_auto():
    assert SourceProbe.pick_best_source({"auto": False}) is None
    assert SourceProbe.pick_best_source({}) is None


def test_fallback_settings_reads_custom_orders(tmp_path: Path):
    """自定义跨平台/跨脚本顺序与各平台指定音源能被正确读取。"""
    cfg = _lx_config(tmp_path, "qdy")
    cfg.lx_settings = SimpleNamespace(
        platform_order="tx,wy,kg",
        script_order="hyw_1_3_1,aggregate",
        platform_sources="wy=aggregate,tx=hyw_1_3_1",
    )
    player = LxMusic(cfg)
    platforms, scripts, sources = player._fallback_settings()
    assert platforms[:3] == ["tx", "wy", "kg"]
    assert scripts == ["hyw_1_3_1", "aggregate"]
    assert sources == {"wy": "aggregate", "tx": "hyw_1_3_1"}


def test_fallback_settings_collapses_legacy_aggregate_ids(tmp_path: Path):
    """旧聚合音源 ID 在跨脚本顺序与平台指定里统一折叠为 aggregate。"""
    cfg = _lx_config(tmp_path, "aggregate")
    cfg.lx_settings = SimpleNamespace(
        platform_order="",
        script_order="qingliang,xinghai,hyw_1_3_1,qdy",
        platform_sources="wy=qingliang,tx=xinghai",
    )
    player = LxMusic(cfg)
    _, scripts, sources = player._fallback_settings()
    assert scripts == ["aggregate", "hyw_1_3_1"]
    assert sources == {"wy": "aggregate", "tx": "aggregate"}


def test_fallback_settings_defaults_without_config(tmp_path: Path):
    """没配 lx_settings 时回退到默认值，不影响现有行为。"""
    cfg = _lx_config(tmp_path, "qdy")
    player = LxMusic(cfg)
    platforms, scripts, sources = player._fallback_settings()
    assert platforms == list(player.SOURCE_ORDER)
    assert scripts == []
    assert sources == {}


def test_ordered_scripts_puts_current_first_and_dedupes(tmp_path: Path):
    """当前音源永远第一轮，跨脚本序列跳过当前脚本并去重。"""
    cfg = _lx_config(tmp_path, "aggregate")
    player = LxMusic(cfg)
    scripts = player._ordered_scripts(
        ["aggregate", "qixuan_45d10645f1", "hyw_1_3_1", "qixuan_45d10645f1"],
        {"wy": "hyw_1_3_1", "tx": "qixuan_45d10645f1"},
    )
    assert scripts[0] == ""  # 当前音源轮
    assert "aggregate" not in scripts  # 当前脚本不重复切
    assert scripts.count("qixuan_45d10645f1") == 1
    assert "xinghai" not in scripts
    assert "hyw_1_3_1" in scripts and "qixuan_45d10645f1" in scripts  # 平台指定的脚本也加入


def test_ordered_scripts_collapses_legacy_aggregate_ids(tmp_path: Path):
    """旧版聚合音源 ID 在跨脚本序列里折叠成一个，不重复切换。"""
    cfg = _lx_config(tmp_path, "aggregate")
    player = LxMusic(cfg)
    scripts = player._ordered_scripts(
        ["qdy", "qingliang", "xinghai", "hyw_1_3_1"], {"wy": "qdy"}
    )
    assert scripts == ["", "hyw_1_3_1"]


@pytest.mark.asyncio
async def test_script_context_restores_subscription(tmp_path: Path):
    """跨脚本上下文临时换 profile，退出后恢复，不影响后续请求。"""
    cfg = _lx_config(tmp_path, "aggregate")
    player = LxMusic(cfg)
    player._subscription = {"name": "current", "api_base": "https://current"}
    async with player._script_context("hyw_1_3_1"):
        assert player._subscription["name"] == "HYWmusic 公益版 v1.3.1"
    assert player._subscription["name"] == "current"
    async with player._script_context("xinghai"):
        assert player._subscription["name"] == "聚合音源"
    assert player._subscription["name"] == "current"


@pytest.mark.asyncio
async def test_fetch_extra_cross_script_retries_until_success(tmp_path: Path, monkeypatch):
    """当前音源解析失败后，跨脚本轮继续解析，成功即返回。"""
    cfg = _lx_config(tmp_path, "aggregate")
    cfg.lx_settings = SimpleNamespace(
        platform_order="wy", script_order="hyw_1_3_1", platform_sources=""
    )
    player = LxMusic(cfg)
    song = Song(
        id="1", source="lx", name="晴天", artists="周杰伦",
        source_params={"platform": "wy", "songId": "1"},
    )
    attempts: list[str] = []

    async def fake_resolve(s, **kwargs):
        # 第一轮（当前音源）失败，第二轮（跨脚本）成功
        attempts.append(player._subscription.get("name", "current") if player._subscription else "current")
        if len(attempts) == 1:
            return None
        return "https://cdn.example.com/song.flac", "flac", None

    monkeypatch.setattr(player, "_resolve_any", fake_resolve)
    result = await player.fetch_extra(song)
    assert result.audio_url == "https://cdn.example.com/song.flac"
    assert len(attempts) == 2  # 当前音源 + 跨脚本各一次
