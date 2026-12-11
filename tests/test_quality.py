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
OFFICIAL_LEVELS = set(SCHEMA["platforms"]["templates"]["netease"]["items"]["quality"]["options"])


def _netease(level: str) -> NetEaseMusic:
    player = object.__new__(NetEaseMusic)
    player._level = level
    return player


def test_netease_chain_descends_to_standard() -> None:
    chain = _netease("master")._quality_chain()
    assert chain[0] == "master"
    assert chain[-1] == "standard"
    assert chain == list(reversed(LEVEL_ORDER))


def test_netease_alias_maps_new_tiers() -> None:
    assert QUALITY_ALIASES["sky"] == "surround"
    assert QUALITY_ALIASES["atmos"] == "surround"
    assert QUALITY_ALIASES["jymaster"] == "master"
    assert QUALITY_ALIASES["flac24bit"] == "hires"
    assert NetEaseMusic._encode_type("master") == "flac"
    assert NetEaseMusic._encode_type("exhigh") == "mp3"


def test_qq_chain_covers_new_tiers() -> None:
    player = object.__new__(QQMusic)
    assert player._quality_chain("master") == list(QUALITY_ORDER)
    assert player._quality_chain("hires") == ["hires", "lossless", "exhigh", "standard"]
    # 全景声按 24bit 处理，不会掉到 128k
    assert QQ_ALIASES["surround"] == "hires"


def test_kuwo_supports_every_schema_level() -> None:
    for level in OFFICIAL_LEVELS:
        assert level in KuwoMusic.QUALITY_TO_BITRATE, level


def test_schema_levels_are_reachable_on_every_platform() -> None:
    for level in OFFICIAL_LEVELS:
        assert level in LEVEL_ORDER, level
        assert level in QUALITY_ORDER or level in QQ_ALIASES, level
