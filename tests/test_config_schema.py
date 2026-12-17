"""配置 schema 与点歌命令解析的测试。"""

from __future__ import annotations

import json
from pathlib import Path

from astrbot.core.config.astrbot_config import AstrBotConfig
from astrbot.core.star.context import Context

from core.config import PluginConfig

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))


def _defaults(node: dict) -> dict:
    """按 schema 生成一份默认配置，template_list 视为空列表。"""
    if node.get("type") == "template_list":
        return []
    if node.get("type") != "object":
        return node.get("default")
    return {key: _defaults(item) for key, item in node.get("items", {}).items()}


def _config(**overrides: object) -> PluginConfig:
    data = {key: _defaults(node) for key, node in SCHEMA.items()}
    data.update(overrides)
    return PluginConfig(AstrBotConfig(data), Context())


def test_schema_defaults_cover_every_field() -> None:
    cfg = _config()
    assert cfg.search_config.song_limit == 5
    assert cfg.search_config.song_prefixes.strip()
    assert cfg.send_config.voice_format == "auto"
    assert cfg.send_config.lyrics_background == "dynamic"
    assert "qq_official" in cfg.send_config.markdown_platforms
    assert cfg.lx_settings.quality == "flac"


def test_song_prefixes_accept_codes_and_names() -> None:
    cfg = _config(
        search_config={
            **_defaults(SCHEMA["search_config"]),
            "song_prefixes": "点歌=\n网易点歌=wy\n来首=网易云\n听歌=全部\n# 注释行\n",
        }
    )
    assert cfg.song_prefix_routes() == [
        ("点歌", None),
        ("网易点歌", "wy"),
        ("来首", "wy"),
        ("听歌", None),
    ]


def test_song_prefixes_skip_unknown_and_duplicate() -> None:
    cfg = _config(
        search_config={
            **_defaults(SCHEMA["search_config"]),
            "song_prefixes": "点歌=\n点歌=wy\n怪东西=不存在\n",
        }
    )
    assert cfg.song_prefix_routes() == [("点歌", None)]


def test_legacy_song_platforms_are_migrated() -> None:
    cfg = _config(
        search_config={
            **_defaults(SCHEMA["search_config"]),
            "song_prefixes": "",
        },
        song_platforms=[
            {"__template_key": "all", "enable": True, "prefix": "点歌", "priority": 1},
            {"__template_key": "wy", "enable": True, "prefix": "网易点歌", "priority": 2},
            {"__template_key": "tx", "enable": False, "prefix": "QQ点歌", "priority": 3},
        ],
    )
    assert cfg.song_prefix_routes() == [("点歌", None), ("网易点歌", "wy")]
    assert "song_platforms" not in cfg.raw_data()


def test_missing_prefix_key_falls_back_to_schema_default() -> None:
    search = _defaults(SCHEMA["search_config"])
    search.pop("song_prefixes")
    cfg = _config(search_config=search)
    routes = cfg.song_prefix_routes()
    assert routes[0] == ("点歌", None)
    assert ("网易点歌", "wy") in routes


def test_lyrics_background_schema_options() -> None:
    background = SCHEMA["send_config"]["items"]["lyrics_background"]
    assert background["options"] == ["dynamic", "blur"]
    assert background["default"] == "dynamic"


def test_lyrics_card_ratio_schema_options() -> None:
    ratio = SCHEMA["send_config"]["items"]["lyrics_card_ratio"]
    assert ratio["options"] == ["auto", "portrait", "square", "landscape", "wide"]
    assert ratio["default"] == "auto"


def test_lyrics_card_show_lyrics_schema_default() -> None:
    show = SCHEMA["send_config"]["items"]["lyrics_card_show_lyrics"]
    assert show["type"] == "bool"
    assert show["default"] is True
