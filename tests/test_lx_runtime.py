"""Offline coverage for the isolated LX script runtime."""

from __future__ import annotations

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


@pytest.mark.asyncio
async def test_runtime_returns_none_without_node():
    runner = LxRuntimeRunner()
    runner._node = None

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
        return "https://cdn.example.com/song.mp3"

    async def playable(url: str):
        return True, ""

    player._runtime.resolve = fake_resolve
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
    assert seen["source"] == "tx"
    assert seen["quality"] == "320k"
    assert seen["music_info"]["songmid"] == "0039MnYb0qxYhV"
    assert callable(seen["request_handler"])


async def async_noop_script(profile: dict) -> str:
    return "const lx = globalThis.lx;"
