"""音质档位与降级链的测试（不联网）。"""

from __future__ import annotations

import json
from pathlib import Path

from core.platform.kuwo import KuwoMusic
from core.platform.netease import (
    LEVEL_ORDER,
    QUALITY_ALIASES,
    NetEaseMusic,
)
from core.platform.qqmusic.qqmusic import (
    QUALITY_ALIASES as QQ_ALIASES,
    QUALITY_ORDER,
    QQMusic,
)

SCHEMA = json.loads(
    (Path(__file__).resolve().parents[1] / "_conf_schema.json").read_text(
        encoding="utf-8"
    )
)
_TEMPLATES = SCHEMA["platforms"]["templates"]
NETEASE_LEVELS = set(_TEMPLATES["netease"]["items"]["quality"]["options"])
KUWO_LEVELS = set(_TEMPLATES["kugou"]["items"]["quality"]["options"])
QQ_LEVELS = set(_TEMPLATES["qqmusic"]["items"]["quality"]["options"])


def _netease(level: str) -> NetEaseMusic:
    player = object.__new__(NetEaseMusic)
    player._level = level
    return player


def test_netease_chain_descends_to_standard() -> None:
    # jymaster 是当前网易云最高档，降级链覆盖全部档位直到 standard
    chain = _netease("jymaster")._quality_chain()
    assert chain[0] == "jymaster"
    assert chain[-1] == "standard"
    assert chain == list(reversed(LEVEL_ORDER[: LEVEL_ORDER.index("jymaster") + 1]))


def test_netease_alias_maps_new_tiers() -> None:
    # 旧档位名 + 新版官方 level 都能识别，并映射到真实 eapi level
    assert QUALITY_ALIASES["sky"] == "sky"
    assert QUALITY_ALIASES["surround"] == "sky"
    assert QUALITY_ALIASES["atmos"] == "dolby"
    assert QUALITY_ALIASES["jymaster"] == "jymaster"
    assert QUALITY_ALIASES["master"] == "jymaster"
    assert QUALITY_ALIASES["flac24bit"] == "hires"
    # 杜比全景声走 mp4 容器，其余高等级档位走 flac
    assert NetEaseMusic._encode_type("dolby") == "mp4"
    assert NetEaseMusic._encode_type("jymaster") == "flac"
    assert NetEaseMusic._encode_type("exhigh") == "mp3"


def test_qq_chain_covers_new_tiers() -> None:
    player = object.__new__(QQMusic)
    # 从 master 起降级，不再包含高于它的 dts/aicode 档位
    assert player._quality_chain("master") == [
        "master",
        "atmos_plus",
        "atmos",
        "aicode",
        "hires",
        "lossless",
        "exhigh",
        "standard",
    ]
    assert player._quality_chain("hires") == [
        "hires",
        "lossless",
        "exhigh",
        "standard",
    ]
    # 全景声现在用真实文件前缀尝试，旧配置名 surround 仍映射到 atmos
    assert QQ_ALIASES["surround"] == "atmos"
    assert QQ_ALIASES["atmos"] == "atmos"
    assert QQ_ALIASES["atmos_plus"] == "atmos_plus"


def test_kuwo_supports_its_schema_levels() -> None:
    for level in KUWO_LEVELS:
        assert level in KuwoMusic.QUALITY_TO_BITRATE, level


def test_schema_levels_are_reachable_on_their_platform() -> None:
    # 网易云新增的 Dolby / Vivid / jymaster 只需其自身与通用档位体系认识
    for level in NETEASE_LEVELS:
        assert level in LEVEL_ORDER, level
    for level in QQ_LEVELS:
        assert level in QUALITY_ORDER or level in QQ_ALIASES, level
