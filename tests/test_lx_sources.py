"""本地导入音源的离线用例：索引读写、解析与选择优先级。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from core.lx_sources import LxSourceStore, autofill_service_url
from core.platform.lx import LxMusic

SCRIPT = """
const API_BASE = 'https://music.example.com';
const CARD_KEY = 'ABCD-1234-EFGH-5678';
const MUSIC_QUALITY = JSON.parse('{"wy":["128k","320k","flac"],"tx":["128k","320k"]}');
"""

CARD_ONLY = """
const CARD_KEY = 'ZZZZ-0000-YYYY-9999';
"""

PLATFORMS = ("netease", "qqmusic", "kugou", "kuwo")


def _item(name: str, **overrides):
    data = {
        "enable": False,
        "priority": 2,
        "quality": "lossless",
        "cookies": "",
        "proxy": "",
        "base_url": "",
        "api_token": "",
        "subscription_url": "",
        "builtin_source": "hyw_1_3_1",
        "trigger_words": [],
        "default_sub_source": "auto",
        "__template_key": name,
    }
    data.update(overrides)
    return SimpleNamespace(**data)


def _config(tmp_path: Path, **overrides) -> SimpleNamespace:
    return SimpleNamespace(
        players=SimpleNamespace(lx=_item("lx", **overrides)),
        platforms=[],
        temp_dir=tmp_path,
        data_dir=tmp_path,
    )


def test_store_roundtrip(tmp_path: Path):
    """写入、选中、删除都要落到索引里，删掉当前项后自动清空选择。"""
    store = LxSourceStore(tmp_path)
    item = store.add(
        SCRIPT,
        name="示例音源",
        api_base="https://music.example.com",
        card_key="ABCD-1234-EFGH-5678",
        platforms=["wy", "tx"],
        qualities={"wy": ["320k"]},
    )

    assert store.active_id() == item["id"]
    assert store.read_script(item["id"]).startswith("\nconst API_BASE")
    assert [entry["name"] for entry in store.items()] == ["示例音源"]

    store.set_active("")
    assert store.active() is None
    store.set_active(item["id"])
    assert store.active()["id"] == item["id"]

    assert store.remove(item["id"]) is True
    assert store.active_id() == ""
    assert store.items() == []
    assert not (tmp_path / "lx_sources" / f"{item['id']}.js").exists()


def test_store_rejects_empty_script(tmp_path: Path):
    store = LxSourceStore(tmp_path)
    with pytest.raises(ValueError):
        store.add(
            "   ",
            name="空",
            api_base="https://x.test",
            card_key="",
            platforms=[],
            qualities={},
        )


def test_import_reads_endpoint_and_selects(tmp_path: Path):
    """导入后服务地址、卡密与平台能力都从脚本里自动读出。"""
    player = LxMusic(_config(tmp_path))

    item = player.import_source("示例音源", SCRIPT)
    info = player.describe_source()

    assert item["api_base"] == "https://music.example.com"
    assert info["origin"] == "local"
    assert info["name"] == "示例音源"
    assert info["api_base"] == "https://music.example.com"
    assert info["card_key"] == "ABCD••••••5678"
    assert info["platforms"] == ["wy", "tx"]
    assert [entry["active"] for entry in info["items"]] == [True]


def test_local_source_precedes_builtin(tmp_path: Path):
    """本地导入优先于内置音源，清空选择后回到内置音源。"""
    player = LxMusic(_config(tmp_path))
    assert player._load_static_source()["origin"] == "builtin"

    player.import_source("示例音源", SCRIPT)
    assert player._load_static_source()["origin"] == "local"

    player.activate_source("")
    builtin = player._load_static_source()
    assert builtin["origin"] == "builtin"
    assert builtin["api_base"] == "https://23.254.145.153"


def test_card_only_script_keeps_current_endpoint(tmp_path: Path):
    """脚本只有卡密时沿用当前服务地址，相当于在同一网关上换卡。"""
    player = LxMusic(_config(tmp_path))

    item = player.import_source("", CARD_ONLY)
    assert item["api_base"] == LxMusic.DEFAULT_API_BASE
    assert player.describe_source()["card_key"] == "ZZZZ••••••9999"


def test_import_rejects_script_without_endpoint(tmp_path: Path):
    player = LxMusic(_config(tmp_path))
    with pytest.raises(ValueError):
        player.import_source("无效", "console.log('no endpoint here');")


def test_subscription_keeps_priority_in_description(tmp_path: Path):
    """填了订阅链接时，描述里要如实标明订阅优先。"""
    player = LxMusic(_config(tmp_path, subscription_url="https://sub.example.com/api"))

    info = player.describe_source()
    assert info["subscription"] is True
    assert info["origin"] == "subscription"
    assert info["pending"] is True


# ---------- 服务地址回填 ----------


class _Saver:
    """带 save_config 桩的 lx_settings 替身，记录写入是否发生。"""

    def __init__(self, base_url: str = ""):
        self.base_url = base_url
        self.saved = 0


def test_autofill_writes_empty_base_url():
    cfg = SimpleNamespace(lx_settings=_Saver())
    matched = autofill_service_url(cfg, {"api_base": "https://src.example.com"})

    assert matched == "https://src.example.com"
    assert cfg.lx_settings.base_url == "https://src.example.com"


def test_autofill_respects_existing_value():
    cfg = SimpleNamespace(lx_settings=_Saver("https://mine.example.com"))

    assert autofill_service_url(cfg, {"api_base": "https://src.example.com"}) is None
    assert cfg.lx_settings.base_url == "https://mine.example.com"


def test_autofill_skips_subscription():
    """订阅拥有服务地址，会变化，不能固化进配置。"""
    cfg = SimpleNamespace(lx_settings=_Saver())

    assert autofill_service_url(cfg, {"api_base": "https://s.example.com", "subscription": True}) is None
    assert autofill_service_url(cfg, {"api_base": "https://s.example.com", "pending": True}) is None
    assert cfg.lx_settings.base_url == ""
