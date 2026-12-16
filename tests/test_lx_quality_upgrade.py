"""高音质档位扩展、别名校验、运行时脚本导入与 URL 导入的离线用例。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from core.lx_runtime import _source_supports
from core.lx_script import (
    is_runtime_script,
    parse_script_metadata,
    parse_source_config,
)
from core.model import Song
from core.platform.lx import LxMusic
from core.quality import (
    LX_QUALITY_CHOICES,
    build_quality_chain,
    normalize_quality,
    resolve_declared_quality,
)
from core.source_probe import SourceProbe

RUNTIME_SCRIPT = """/**
 * @name 测试运行时音源
 * @version 2.3.1
 * @author 测试作者
 * @description 仅用于离线测试
 */
const lx = globalThis.lx;
lx.on(lx.EVENT_NAMES.request, async () => "https://cdn.example.com/a.mp3");
lx.send(lx.EVENT_NAMES.inited, {
  sources: {
    wy: { name: '网易云', type: 'music', actions: ['musicUrl'], qualitys: ['128k', '320k', 'flac', 'hires', 'master'] },
    tx: { name: 'QQ', type: 'music', actions: ['musicUrl'], qualitys: ['128k', '320k', 'flac24bit'] },
  },
});
"""

GATEWAY_SCRIPT = """
const API_BASE = 'https://gw.example.com';
const CARD_KEY = 'ABCD-1234-EFGH-5678';
"""


def _config(tmp_path: Path, **overrides) -> SimpleNamespace:
    lx = SimpleNamespace(
        enable=True,
        priority=1,
        quality="flac",
        cookies="",
        proxy="",
        base_url="",
        api_token="",
        subscription_url="",
        builtin_source="qixuan_45d10645f1",
        trigger_words=[],
        default_sub_source="auto",
        quality_fallback_mode="step_by_step",
    )
    for key, value in overrides.items():
        setattr(lx, key, value)
    return SimpleNamespace(
        players=SimpleNamespace(lx=lx),
        lx_settings=SimpleNamespace(
            quality_fallback_mode=getattr(lx, "quality_fallback_mode", "step_by_step")
        ),
        platforms=[],
        temp_dir=tmp_path,
        data_dir=tmp_path,
    )


# ---------- 档位元数据与降级规则 ----------


def test_quality_choices_and_aliases():
    assert LX_QUALITY_CHOICES[0] == "master" and LX_QUALITY_CHOICES[-1] == "128k"
    assert normalize_quality("standard") == "128k"
    assert normalize_quality("lossless") == "flac"
    assert normalize_quality("surround") == "atmos"
    assert normalize_quality("Master") == "master"


def test_chain_never_upgrades_and_only_uses_declared():
    declared = ["128k", "320k", "flac", "hires", "flac24bit", "master"]
    assert build_quality_chain("master", declared)[0] == "master"
    chain = build_quality_chain("flac", declared)
    assert chain == ["flac", "320k", "128k"]
    # 目标档位未声明时，从不超过目标档位的最高已声明档位开始（不拿 master 顶 jymaster）
    assert build_quality_chain("jymaster", declared) == [
        "flac24bit",
        "hires",
        "flac",
        "320k",
        "128k",
    ]
    # 声明里只有更高档位时，不升档
    assert build_quality_chain("128k", ["flac"]) == []


def test_chain_alias_and_fallback_modes():
    declared = ["hires", "flac", "320k", "128k"]
    assert resolve_declared_quality("flac24bit", declared) == "hires"
    assert build_quality_chain("hires", declared) == ["hires", "flac", "320k", "128k"]
    assert build_quality_chain("hires", declared, "direct_128k") == ["hires", "128k"]
    assert build_quality_chain("hires", declared, "off") == ["hires"]
    assert build_quality_chain("flac", declared, "direct_128k") == ["flac", "128k"]


# ---------- 栖弦最新脚本能力 ----------


def test_qixuan_builtin_declares_high_qualities(tmp_path: Path):
    player = LxMusic(_config(tmp_path))
    profile = player._load_builtin()
    assert "master" in profile["qualities"]["wy"]
    assert "jymaster" in profile["qualities"]["wy"]
    assert "atmos_plus" in profile["qualities"]["tx"]
    assert "hires" in profile["qualities"]["kg"]

    player._subscription = profile
    chain = player._quality_chain("wy", "master")
    assert chain[0] == "master"
    assert "jymaster" in chain and chain[-1] == "128k"
    # 请求无损时不会拿高音质档位来顶
    lossless_chain = player._quality_chain("wy", "flac")
    assert lossless_chain == ["flac", "320k", "128k"]


def test_qixuan_runtime_music_info_has_high_types(tmp_path: Path):
    player = LxMusic(_config(tmp_path))
    player._subscription = player._load_builtin()
    song = Song(
        id="1",
        source="lx",
        name="晴天",
        artists="周杰伦",
        source_params={"platform": "wy", "songId": "1"},
    )
    info = player._runtime_music_info(song, "wy", "master", {"songId": "1"})
    types = {item["type"] for item in info["types"]}
    assert {"master", "jymaster", "atmos_plus", "hires", "flac24bit", "flac"} <= types
    assert info["type"] == "master"
    assert info["_types"]["master"]["size"] == ""


def test_plan_qualities_respects_fallback_mode(tmp_path: Path):
    player = LxMusic(_config(tmp_path, quality_fallback_mode="direct_128k"))
    assert player._plan_qualities("master") == ["master", "128k"]
    player._subscription = {"channels": ["gd"], "qualities": {}}
    assert player._quality_chain("wy", "flac") == ["flac", "128k"]

    off_player = LxMusic(_config(tmp_path, quality_fallback_mode="off"))
    assert off_player._plan_qualities("flac") == ["flac"]


# ---------- 运行时分平台/音质别名 ----------


def test_source_supports_quality_and_platform_aliases():
    init = {
        "sources": {
            "sd": {"actions": ["musicUrl"], "qualitys": ["master", "flac"]},
        }
    }
    assert _source_supports(init, "qs", "flac")
    assert _source_supports({"sources": {"wy": {"actions": ["musicUrl"], "qualitys": ["jymaster"]}}}, "wy", "master")
    # 不允许用未声明的更高档位
    assert not _source_supports(
        {"sources": {"wy": {"actions": ["musicUrl"], "qualitys": ["master"]}}},
        "wy",
        "flac",
    )
    assert not _source_supports(init, "qs", "hires")


# ---------- 脚本解析与本地运行时导入 ----------


def test_parse_script_metadata_and_source_config():
    meta = parse_script_metadata(RUNTIME_SCRIPT)
    assert meta == {
        "name": "测试运行时音源",
        "version": "2.3.1",
        "author": "测试作者",
        "description": "仅用于离线测试",
    }
    sources = parse_source_config(RUNTIME_SCRIPT)
    assert list(sources["wy"]) == ["128k", "320k", "flac", "hires", "master"]
    assert list(sources["tx"]) == ["128k", "320k", "flac24bit"]
    assert is_runtime_script(RUNTIME_SCRIPT)


def test_bundled_qixuan_source_config_matches_manifest(tmp_path: Path):
    script = (Path(__file__).resolve().parents[1] / "builtin_lx" / "qixuan_45d10645f1.js").read_text(
        encoding="utf-8"
    )
    sources = parse_source_config(script)
    player = LxMusic(_config(tmp_path))
    profile = player._load_builtin()
    for platform, qualities in sources.items():
        assert set(profile["qualities"][platform]) == set(qualities)


@pytest.mark.asyncio
async def test_import_runtime_script_creates_local_runtime_profile(tmp_path: Path):
    player = LxMusic(_config(tmp_path))
    item = player.import_source("", RUNTIME_SCRIPT)
    assert item["runtime"] == "node"
    assert item["name"] == "测试运行时音源"
    assert item["version"] == "2.3.1"
    assert set(item["platforms"]) == {"wy", "tx"}

    profile = player._load_static_source()
    assert profile["origin"] == "local"
    assert profile["runtime"] == "node"
    assert profile["channels"] == ["lx_runtime"]
    assert profile["local_id"] == item["id"]
    assert list(profile["qualities"]["wy"]) == ["128k", "320k", "flac", "hires", "master"]

    script = await player._runtime_script(profile)
    assert script is not None and "EVENT_NAMES.request" in script


@pytest.mark.asyncio
async def test_import_source_url_downloads_and_rejects_non_script(tmp_path: Path):
    player = LxMusic(_config(tmp_path))

    async def fake_request(url, **kwargs):
        if url.endswith("ok.js"):
            return RUNTIME_SCRIPT
        if url.endswith("page.html"):
            return "<!DOCTYPE html><html><body>not a script</body></html>"
        return None

    player._request = fake_request  # type: ignore[method-assign]
    item = await player.import_source_url("https://scripts.example.com/ok.js")
    assert item["runtime"] == "node"
    assert item["source_url"] == "https://scripts.example.com/ok.js"

    with pytest.raises(ValueError):
        await player.import_source_url("https://scripts.example.com/page.html")
    with pytest.raises(ValueError):
        await player.import_source_url("http://127.0.0.1/ok.js")
    with pytest.raises(ValueError):
        await player.import_source_url("")


# ---------- 探测结果排序支持高音质 ----------


def test_pick_best_source_prefers_master_over_flac():
    result = {
        "auto": True,
        "sources": {
            "a": {"platforms": {"wy": {"qualities": {"flac": {"ok": True}}}}},
            "b": {"platforms": {"wy": {"qualities": {"master": {"ok": True}}}}},
            "c": {"platforms": {"tx": {"qualities": {"atmos_plus": {"ok": True}}}}},
        },
    }
    assert SourceProbe.pick_best_source(result) == "b"
