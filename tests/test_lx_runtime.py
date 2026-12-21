"""Offline coverage for the isolated LX script runtime."""

from __future__ import annotations

import asyncio
import shutil
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.lx_runtime import LxRuntimeRunner, _source_supports, is_public_http_url
from core.model import Song
from core.platform.lx import LxMusic


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://cdn.example.com/a.mp3", True),
        ("http://127.0.0.1/a", False),
        ("http://10.0.0.1/a", False),
        ("http://[::1]/a", False),
        ("http://localhost/a", False),
        ("http://service.local/a", False),
        ("file:///etc/passwd", False),
        ("https://user:pass@example.com/a", False),
        ("https://example.com:99999/a", False),
        ("https://example.com/" + "x" * 2050, False),
    ],
)
def test_is_public_http_url(url: str, expected: bool):
    assert is_public_http_url(url) is expected


def test_source_supports_requires_declared_platform_and_quality():
    init = {
        "sources": {
            "wy": {"actions": ["musicUrl"], "qualitys": ["128k", "320k"]}
        }
    }
    assert _source_supports(init, "wy", "320k")
    assert not _source_supports(init, "wy", "flac")
    assert not _source_supports(init, "tx", "320k")
    assert not _source_supports(
        {"sources": {"wy": {"actions": ["lyric"], "qualitys": ["320k"]}}},
        "wy",
        "320k",
    )


@pytest.mark.asyncio
@pytest.mark.skipif(not shutil.which("node"), reason="Node.js is not installed")
async def test_runtime_executes_lx_handler_and_services_http_rpc():
    runner = LxRuntimeRunner()
    calls: list[tuple[str, str]] = []

    async def request_handler(url: str, options: dict):
        calls.append((url, options.get("method", "GET")))
        return {
            "statusCode": 200,
            "headers": {"content-type": "application/json"},
            "body": '{"url":"https://cdn.example.com/track.mp3"}',
        }

    script = r"""
const lx = globalThis.lx;
lx.on(lx.EVENT_NAMES.request, async (payload) => {
  const result = await new Promise((resolve, reject) => {
    lx.request("https://api.example.com/resolve", { method: "POST", body: "{}" }, (error, response) => {
      if (error) reject(error);
      else resolve(response);
    });
  });
  if (result.statusCode !== 200) throw new Error("bad status");
  return { url: JSON.parse(result.body).url };
});
lx.send(lx.EVENT_NAMES.inited, {
  sources: { wy: { actions: ["musicUrl"], qualitys: ["320k"] } }
});
"""
    url = await runner.resolve(
        script,
        source="wy",
        quality="320k",
        music_info={"id": "1", "title": "test"},
        request_handler=request_handler,
        timeout=8,
    )
    assert url == "https://cdn.example.com/track.mp3"
    assert calls == [("https://api.example.com/resolve", "POST")]
    await runner.close()


@pytest.mark.asyncio
@pytest.mark.skipif(not shutil.which("node"), reason="Node.js is not installed")
async def test_runtime_blocks_local_http_rpc_targets():
    runner = LxRuntimeRunner()
    calls: list[str] = []

    async def request_handler(url: str, options: dict):
        calls.append(url)
        return {"statusCode": 200, "body": "{}", "headers": {}}

    script = r"""
const lx = globalThis.lx;
lx.on(lx.EVENT_NAMES.request, async () => {
  try {
    await new Promise((resolve, reject) => lx.request("http://127.0.0.1/admin", (error, response) => {
      if (error) reject(error); else resolve(response);
    }));
  } catch (_) {}
  return "https://cdn.example.com/fallback.mp3";
});
lx.send(lx.EVENT_NAMES.inited, {
  sources: { wy: { actions: ["musicUrl"], qualitys: ["128k"] } }
});
"""
    url = await runner.resolve(
        script,
        source="wy",
        quality="128k",
        music_info={},
        request_handler=request_handler,
        timeout=8,
    )
    assert url == "https://cdn.example.com/fallback.mp3"
    assert calls == []
    await runner.close()


@pytest.mark.asyncio
@pytest.mark.skipif(not shutil.which("node"), reason="Node.js is not installed")
async def test_runtime_vm_does_not_expose_node_process():
    runner = LxRuntimeRunner()

    async def request_handler(url: str, options: dict):
        raise AssertionError("script should not need network")

    script = r"""
const lx = globalThis.lx;
lx.on(lx.EVENT_NAMES.request, async () => {
  try { return lx.request.constructor("return process")().version; }
  catch (_) { return "https://cdn.example.com/fallback.mp3"; }
});
lx.send(lx.EVENT_NAMES.inited, {
  sources: { wy: { actions: ["musicUrl"], qualitys: ["128k"] } }
});
"""
    url = await runner.resolve(
        script,
        source="wy",
        quality="128k",
        music_info={},
        request_handler=request_handler,
        timeout=8,
    )
    assert url == "https://cdn.example.com/fallback.mp3"
    await runner.close()


@pytest.mark.asyncio
@pytest.mark.skipif(not shutil.which("node"), reason="Node.js is not installed")
async def test_runtime_rejects_undeclared_quality_and_missing_url():
    runner = LxRuntimeRunner()

    async def request_handler(url: str, options: dict):
        raise AssertionError("script did not need network")

    script = r"""
const lx = globalThis.lx;
lx.on(lx.EVENT_NAMES.request, async () => "https://cdn.example.com/track.mp3");
lx.send(lx.EVENT_NAMES.inited, {
  sources: { wy: { actions: ["musicUrl"], qualitys: ["128k"] } }
});
"""
    url = await runner.resolve(
        script,
        source="wy",
        quality="flac",
        music_info={},
        request_handler=request_handler,
        timeout=8,
    )
    assert url is None

    missing_url_script = r"""
const lx = globalThis.lx;
lx.on(lx.EVENT_NAMES.request, async () => null);
lx.send(lx.EVENT_NAMES.inited, {
  sources: { wy: { actions: ["musicUrl"], qualitys: ["128k"] } }
});
"""
    assert await runner.resolve(
        missing_url_script,
        source="wy",
        quality="128k",
        music_info={},
        request_handler=request_handler,
        timeout=8,
    ) is None
    await runner.close()


@pytest.mark.asyncio
async def test_runtime_returns_none_without_node(monkeypatch):
    from core import node_env

    runner = LxRuntimeRunner()
    monkeypatch.setattr(node_env, "find_node", lambda: None)

    async def request_handler(url: str, options: dict):
        raise AssertionError("no process should start")

    assert await runner.resolve(
        "not executed",
        source="wy",
        quality="128k",
        music_info={},
        request_handler=request_handler,
    ) is None


def _player_config(tmp_path: Path, builtin: str) -> SimpleNamespace:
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


@pytest.mark.asyncio
async def test_qixuan_profile_script_is_cached_and_music_info_is_lx_compatible(tmp_path):
    player = LxMusic(_player_config(tmp_path, "qixuan_45d10645f1"))
    profile = player._load_builtin()
    assert profile is not None
    assert profile["id"] == "qixuan_45d10645f1"
    assert profile["runtime"] == "node"
    assert profile["channels"] == ["lx_runtime"]

    script = await player._runtime_script(profile)
    assert script is not None and "EVENT_NAMES.request" in script
    assert await player._runtime_script(profile) == script

    player._subscription = profile
    song = Song(
        id="qq-song",
        source="lx",
        name="测试歌曲",
        artists="测试歌手",
        source_params={
            "platform": "tx",
            "songmid": "0039MnYb0qxYhV",
            "songId": "0039MnYb0qxYhV",
        },
    )
    info = player._runtime_music_info(
        song,
        "tx",
        "320k",
        {"songmid": "0039MnYb0qxYhV", "songId": "0039MnYb0qxYhV"},
    )
    assert info["id"] == "0039MnYb0qxYhV"
    assert info["songmid"] == "0039MnYb0qxYhV"
    assert info["title"] == "测试歌曲"
    assert info["artist"] == info["singer"] == "测试歌手"
    assert {item["type"] for item in info["types"]} >= {"128k", "320k", "flac"}


def test_runtime_music_info_omits_empty_ids_for_nullish_fallback(tmp_path):
    """LX 脚本用 `hash ?? songmid ?? id` 取 ID，空串会被误当成有效值。

    对网易云歌曲，hash/copyrightId 不可用时应省略字段，让脚本回退到 songmid/id，
    而不是写入 "" 触发「无法获取歌曲ID」。
    """
    player = LxMusic(_player_config(tmp_path, "qixuan_45d10645f1"))
    song = Song(
        id="29743675",
        source="lx",
        name="晴天",
        artists="周杰伦",
        source_params={"platform": "wy", "songId": "29743675"},
    )
    info = player._runtime_music_info(
        song, "wy", "128k", {"platform": "wy", "songId": "29743675"}
    )
    assert info["id"] == "29743675"
    assert info["songId"] == "29743675"
    # 空 ID 字段必须省略，绝不能是 ""
    for key in ("hash", "copyrightId", "songmid", "mid"):
        assert key not in info or str(info[key]).strip(), f"{key} 不应为空串"
    # 酷狗歌曲有 hash 时应正常写入
    kg_song = Song(
        id="hash-abc",
        source="lx",
        name="歌",
        source_params={"platform": "kg", "hash": "hash-abc"},
    )
    kg_info = player._runtime_music_info(
        kg_song, "kg", "320k", {"platform": "kg", "hash": "hash-abc"}
    )
    assert kg_info["hash"] == "hash-abc"


@pytest.mark.asyncio
@pytest.mark.skipif(not shutil.which("node"), reason="Node.js is not installed")
async def test_bundled_qixuan_script_runs_with_lx_bridge(tmp_path):
    player = LxMusic(_player_config(tmp_path, "qixuan_45d10645f1"))
    profile = player._load_builtin()
    assert profile is not None
    script = await player._runtime_script(profile)
    assert script is not None
    calls = 0

    async def unavailable_source(url: str, options: dict):
        nonlocal calls
        calls += 1
        return {"statusCode": 503, "headers": {}, "body": "{}"}

    url = await player._runtime.resolve(
        script,
        source="wy",
        quality="128k",
        music_info={
            "id": "186016",
            "songId": "186016",
            "songmid": "186016",
            "title": "测试歌曲",
            "name": "测试歌曲",
            "artist": "测试歌手",
            "singer": "测试歌手",
            "type": "128k",
        },
        request_handler=unavailable_source,
        timeout=12,
    )
    assert calls > 0
    assert url is None
    assert player._runtime.cached_worker_count == 1
    await player.close()
    assert player._runtime.cached_worker_count == 0


@pytest.mark.asyncio
async def test_runtime_resolver_is_injected_into_lx_channel(tmp_path):
    player = LxMusic(_player_config(tmp_path, "qixuan_45d10645f1"))
    profile = player._load_builtin()
    assert profile is not None
    player._subscription = profile
    player._subscription_checked_at = time.time()
    player._runtime_script = async_noop_script
    seen: dict = {}

    async def fake_resolve(script: str, **kwargs):
        seen.update(kwargs)
        return {
            "url": "https://cdn.example.com/song.mp3",
            "headers": {"Referer": "https://music.example/"},
        }

    async def playable(url: str):
        return True, ""

    player._runtime.resolve_ex = fake_resolve
    player.probe_audio_url = playable
    song = Song(
        id="qq-song",
        source="lx",
        name="测试歌曲",
        artists="测试歌手",
        source_params={
            "platform": "tx",
            "songmid": "0039MnYb0qxYhV",
            "songId": "0039MnYb0qxYhV",
        },
    )

    url = await player._resolve_audio_url(song, dict(song.source_params), "320k")
    assert url == "https://cdn.example.com/song.mp3"
    assert player._download_headers(url)["Referer"] == "https://music.example/"
    assert seen["source"] == "tx"
    assert seen["quality"] == "320k"
    assert seen["music_info"]["songmid"] == "0039MnYb0qxYhV"
    assert callable(seen["request_handler"])


async def async_noop_script(profile: dict) -> str:
    return "const lx = globalThis.lx;"


@pytest.mark.asyncio
@pytest.mark.skipif(not shutil.which("node"), reason="Node.js is not installed")
async def test_runtime_supports_lx_buffer_crypto_and_script_info():
    runner = LxRuntimeRunner()

    async def request_handler(url: str, options: dict):
        raise AssertionError("script did not need network")

    script = r"""
const lx = globalThis.lx;
lx.on(lx.EVENT_NAMES.request, async () => {
  const a = lx.utils.buffer.bufToString(lx.utils.buffer.from("测试abc", "utf-8"), "base64");
  const b = Buffer.from("测试abc", "utf-8").toString("base64");
  const hex = lx.utils.buffer.bufToString(Buffer.from([0x00, 0x7f, 0xff]), "hex");
  const round = lx.utils.buffer.bufToString(lx.utils.buffer.from(a, "base64"), "utf-8");
  const md5 = lx.utils.crypto.md5("abc");
  const isBuf = Buffer.isBuffer(Buffer.from("x"));
  const rawHasScript = lx.currentScriptInfo.rawScript.includes("const lx = globalThis.lx");
  const enc = lx.utils.buffer.bufToString(
    lx.utils.crypto.aesEncrypt("hello", "aes-128-ecb", "0123456789abcdef", ""),
    "hex"
  );
  if (
    a !== b || a !== "5rWL6K+VYWJj" || hex !== "007fff" || round !== "测试abc" ||
    md5 !== "900150983cd24fb0d6963f7d28e17f72" || !isBuf || !rawHasScript || enc.length !== 32
  ) {
    throw new Error("assert failed: " + JSON.stringify({ a, b, hex, round, md5, isBuf, rawHasScript, enc }));
  }
  return {
    url: "https://cdn.example.com/a.mp3",
    headers: { Referer: "https://music.example/", Host: "evil.example", "X-Test": "1" },
  };
});
lx.send(lx.EVENT_NAMES.inited, {
  sources: { wy: { actions: ["musicUrl"], qualitys: ["128k"] } }
});
"""
    result = await runner.resolve_ex(
        script,
        source="wy",
        quality="128k",
        music_info={},
        request_handler=request_handler,
        timeout=8,
    )
    assert result is not None
    assert result["url"] == "https://cdn.example.com/a.mp3"
    assert result["headers"] == {"Referer": "https://music.example/", "X-Test": "1"}
    await runner.close()


@pytest.mark.asyncio
@pytest.mark.skipif(not shutil.which("node"), reason="Node.js is not installed")
async def test_runtime_supports_hls_result_and_timer_arguments():
    runner = LxRuntimeRunner()

    async def request_handler(url: str, options: dict):
        raise AssertionError("script did not need network")

    script = r"""
const lx = globalThis.lx;
lx.on(lx.EVENT_NAMES.request, () => new Promise((resolve) => {
  setTimeout((prefix, suffix) => {
    const timer = setInterval((mark) => {
      clearInterval(timer);
      resolve({ hlsPlaylistUrl: prefix + suffix + mark });
    }, 4, ".m3u8");
  }, 4, "https://cdn.example.com/", "live");
}));
lx.send(lx.EVENT_NAMES.inited, {
  sources: { tx: { actions: ["musicUrl"], qualitys: ["320k"] } }
});
"""
    result = await runner.resolve_ex(
        script,
        source="tx",
        quality="320k",
        music_info={},
        request_handler=request_handler,
        timeout=8,
    )
    assert result is not None
    assert result["url"] == "https://cdn.example.com/live.m3u8"
    await runner.close()


@pytest.mark.asyncio
@pytest.mark.skipif(not shutil.which("node"), reason="Node.js is not installed")
async def test_runtime_rate_limit_triggers_cooldown():
    from core.lx_runtime import is_rate_limit_error

    assert is_rate_limit_error("HTTP 429 Too Many Requests")
    assert is_rate_limit_error("请求过于频繁，请 15 秒后再试")
    assert not is_rate_limit_error("HTTP 503")

    runner = LxRuntimeRunner()
    calls: list[str] = []

    async def request_handler(url: str, options: dict):
        calls.append(url)
        return {"statusCode": 429, "headers": {}, "body": "rate limited"}

    script = r"""
const lx = globalThis.lx;
lx.on(lx.EVENT_NAMES.request, async () => {
  const resp = await new Promise((resolve, reject) => {
    lx.request("https://api.example.com/resolve", (error, response) => {
      if (error) reject(error); else resolve(response);
    });
  });
  if (resp.statusCode === 429) throw new Error("HTTP 429 Too Many Requests");
  return "https://cdn.example.com/ok.mp3";
});
lx.send(lx.EVENT_NAMES.inited, {
  sources: { wy: { actions: ["musicUrl"], qualitys: ["128k"] } }
});
"""
    first = await runner.resolve_ex(
        script,
        source="wy",
        quality="128k",
        music_info={},
        request_handler=request_handler,
        timeout=8,
    )
    assert first is None
    assert calls == ["https://api.example.com/resolve"]

    second = await runner.resolve(
        script,
        source="wy",
        quality="320k",
        music_info={},
        request_handler=request_handler,
        timeout=8,
    )
    assert second is None
    assert calls == ["https://api.example.com/resolve"]
    await runner.close()


@pytest.mark.asyncio
@pytest.mark.skipif(not shutil.which("node"), reason="Node.js is not installed")
async def test_runtime_reuses_sandbox_across_calls():
    """同一脚本只启动一次 Node 进程，脚本上下文在多次解析间保持存活。"""
    runner = LxRuntimeRunner()

    async def request_handler(url: str, options: dict):
        raise AssertionError("script should not need network")

    script = r"""
const lx = globalThis.lx;
let calls = 0;
lx.on(lx.EVENT_NAMES.request, async (payload) => {
  calls += 1;
  return { url: "https://cdn.example.com/track-" + payload.source + "-" + calls + ".mp3" };
});
lx.send(lx.EVENT_NAMES.inited, {
  sources: { wy: { actions: ["musicUrl"], qualitys: ["128k"] } }
});
"""
    try:
        first = await runner.resolve_ex(
            script,
            source="wy",
            quality="128k",
            music_info={"id": "1"},
            request_handler=request_handler,
            timeout=8,
        )
        second = await runner.resolve_ex(
            script,
            source="wy",
            quality="128k",
            music_info={"id": "2"},
            request_handler=request_handler,
            timeout=8,
        )
        assert first is not None and first["url"] == "https://cdn.example.com/track-wy-1.mp3"
        assert second is not None and second["url"] == "https://cdn.example.com/track-wy-2.mp3"
        assert runner._spawn_count == 1
        assert runner.cached_worker_count == 1
    finally:
        await runner.close()
    assert runner.cached_worker_count == 0


@pytest.mark.asyncio
@pytest.mark.skipif(not shutil.which("node"), reason="Node.js is not installed")
async def test_runtime_different_scripts_use_separate_sandboxes():
    runner = LxRuntimeRunner()

    async def request_handler(url: str, options: dict):
        raise AssertionError("script should not need network")

    template = r"""
const lx = globalThis.lx;
lx.on(lx.EVENT_NAMES.request, async () => ({ url: "https://cdn.example.com/%s.mp3" }));
lx.send(lx.EVENT_NAMES.inited, {
  sources: { wy: { actions: ["musicUrl"], qualitys: ["128k"] } }
});
"""
    try:
        first = await runner.resolve(
            template % "one",
            source="wy",
            quality="128k",
            music_info={},
            request_handler=request_handler,
            timeout=8,
        )
        second = await runner.resolve(
            template % "two",
            source="wy",
            quality="128k",
            music_info={},
            request_handler=request_handler,
            timeout=8,
        )
        assert first == "https://cdn.example.com/one.mp3"
        assert second == "https://cdn.example.com/two.mp3"
        assert runner._spawn_count == 2
        assert runner.cached_worker_count == 2
    finally:
        await runner.close()


@pytest.mark.asyncio
@pytest.mark.skipif(not shutil.which("node"), reason="Node.js is not installed")
async def test_runtime_timeout_rebuilds_sandbox():
    runner = LxRuntimeRunner()

    async def request_handler(url: str, options: dict):
        raise AssertionError("script should not need network")

    script = r"""
const lx = globalThis.lx;
lx.on(lx.EVENT_NAMES.request, async (payload) => {
  if (payload.info.musicInfo.hang) await new Promise(() => {});
  return { url: "https://cdn.example.com/ok.mp3" };
});
lx.send(lx.EVENT_NAMES.inited, {
  sources: { wy: { actions: ["musicUrl"], qualitys: ["128k"] } }
});
"""
    try:
        hung = await runner.resolve(
            script,
            source="wy",
            quality="128k",
            music_info={"hang": True},
            request_handler=request_handler,
            timeout=1.0,
        )
        assert hung is None
        assert runner.cached_worker_count == 0
        ok = await runner.resolve(
            script,
            source="wy",
            quality="128k",
            music_info={},
            request_handler=request_handler,
            timeout=8,
        )
        assert ok == "https://cdn.example.com/ok.mp3"
        assert runner._spawn_count == 2
    finally:
        await runner.close()


@pytest.mark.asyncio
@pytest.mark.skipif(not shutil.which("node"), reason="Node.js is not installed")
async def test_runtime_business_error_keeps_worker_alive():
    runner = LxRuntimeRunner()

    async def request_handler(url: str, options: dict):
        raise AssertionError("script should not need network")

    script = r"""
const lx = globalThis.lx;
lx.on(lx.EVENT_NAMES.request, async (payload) => {
  if (payload.info.musicInfo.bad) return null;
  return { url: "https://cdn.example.com/ok.mp3" };
});
lx.send(lx.EVENT_NAMES.inited, {
  sources: { wy: { actions: ["musicUrl"], qualitys: ["128k"] } }
});
"""
    try:
        bad = await runner.resolve(
            script,
            source="wy",
            quality="128k",
            music_info={"bad": True},
            request_handler=request_handler,
            timeout=8,
        )
        assert bad is None
        ok = await runner.resolve(
            script,
            source="wy",
            quality="128k",
            music_info={},
            request_handler=request_handler,
            timeout=8,
        )
        assert ok == "https://cdn.example.com/ok.mp3"
        assert runner._spawn_count == 1
    finally:
        await runner.close()


@pytest.mark.asyncio
@pytest.mark.skipif(not shutil.which("node"), reason="Node.js is not installed")
async def test_runtime_concurrent_calls_use_isolated_workers():
    runner = LxRuntimeRunner()

    async def request_handler(url: str, options: dict):
        raise AssertionError("script should not need network")

    script = r"""
const lx = globalThis.lx;
lx.on(lx.EVENT_NAMES.request, (payload) => new Promise((resolve) => {
  setTimeout(() => {
    resolve({ url: "https://cdn.example.com/id-" + payload.info.musicInfo.id + ".mp3" });
  }, 30);
}));
lx.send(lx.EVENT_NAMES.inited, {
  sources: { wy: { actions: ["musicUrl"], qualitys: ["128k"] } }
});
"""
    try:
        first, second = await asyncio.gather(
            runner.resolve(
                script,
                source="wy",
                quality="128k",
                music_info={"id": "a"},
                request_handler=request_handler,
                timeout=8,
            ),
            runner.resolve(
                script,
                source="wy",
                quality="128k",
                music_info={"id": "b"},
                request_handler=request_handler,
                timeout=8,
            ),
        )
        assert first == "https://cdn.example.com/id-a.mp3"
        assert second == "https://cdn.example.com/id-b.mp3"
        assert runner._spawn_count == 2
        # 临时并发沙箱用完即回收，只保留常驻的那个
        assert runner.cached_worker_count == 1
    finally:
        await runner.close()


@pytest.mark.asyncio
@pytest.mark.skipif(not shutil.which("node"), reason="Node.js is not installed")
async def test_runtime_idle_reaper_reclaims_worker():
    runner = LxRuntimeRunner()
    runner.IDLE_TTL_SECONDS = 0.15

    async def request_handler(url: str, options: dict):
        raise AssertionError("script should not need network")

    script = r"""
const lx = globalThis.lx;
lx.on(lx.EVENT_NAMES.request, async () => ({ url: "https://cdn.example.com/a.mp3" }));
lx.send(lx.EVENT_NAMES.inited, {
  sources: { wy: { actions: ["musicUrl"], qualitys: ["128k"] } }
});
"""
    try:
        assert await runner.resolve(
            script,
            source="wy",
            quality="128k",
            music_info={},
            request_handler=request_handler,
            timeout=8,
        )
        assert runner.cached_worker_count == 1
        await asyncio.sleep(0.45)
        assert runner.cached_worker_count == 0
    finally:
        await runner.close()


@pytest.mark.asyncio
@pytest.mark.skipif(not shutil.which("node"), reason="Node.js is not installed")
async def test_runtime_close_terminates_cached_process():
    runner = LxRuntimeRunner()

    async def request_handler(url: str, options: dict):
        raise AssertionError("script should not need network")

    script = r"""
const lx = globalThis.lx;
lx.on(lx.EVENT_NAMES.request, async () => ({ url: "https://cdn.example.com/a.mp3" }));
lx.send(lx.EVENT_NAMES.inited, {
  sources: { wy: { actions: ["musicUrl"], qualitys: ["128k"] } }
});
"""
    await runner.resolve(
        script,
        source="wy",
        quality="128k",
        music_info={},
        request_handler=request_handler,
        timeout=8,
    )
    worker = next(iter(runner._workers.values()))
    assert worker.process.returncode is None
    await runner.close()
    assert runner.cached_worker_count == 0
    assert worker.process.returncode is not None
