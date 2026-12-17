"""QQ 音乐音质档位与文件类型映射的离线测试（不联网）。"""

from __future__ import annotations

from types import SimpleNamespace

from core.config import MusicPlayerConfig
from core.platform.qqmusic.qqmusic import (
    QUALITY_FILE_TYPES,
    QUALITY_ORDER,
    QQMusic,
)

PLUGIN_DIR = __import__("pathlib").Path(__file__).resolve().parents[1]


def _player(quality: str = "master") -> QQMusic:
    item = {
        "__template_key": "qqmusic",
        "enable": True,
        "priority": 3,
        "quality": quality,
    }
    cfg = SimpleNamespace(
        players=MusicPlayerConfig([item]), temp_dir=PLUGIN_DIR / ".test-tmp"
    )
    return QQMusic(cfg)


def test_every_quality_has_file_specs() -> None:
    for quality in QUALITY_ORDER:
        assert quality in QUALITY_FILE_TYPES, quality
        specs = QUALITY_FILE_TYPES[quality]
        assert specs and all(len(spec) == 2 for spec in specs)


def test_reference_file_codes_are_present() -> None:
    """All 17 official file-type codes are mapped to a tier."""
    all_codes = {code for specs in QUALITY_FILE_TYPES.values() for code, _ in specs}
    expected = {
        "DT03", "AI00", "Q000", "Q001", "Q003", "D004", "TL01", "F000",
        "O801", "O800", "O600", "O400", "M800", "M500", "C600", "C400", "C200",
    }
    assert expected.issubset(all_codes)


def test_quality_code_maps_to_primary_prefix() -> None:
    assert QQMusic._quality_code("master") == "AI00"
    assert QQMusic._quality_code("atmos") == "D004"
    assert QQMusic._quality_code("atmos_plus") == "Q003"
    assert QQMusic._quality_code("standard") == "M500"
    assert QQMusic._quality_code("unknown") == ""


def test_supported_qualities_match_order() -> None:
    player = _player()
    assert tuple(player.supported_audio_qualities) == QUALITY_ORDER
    assert player.QUALITY_FILES is QUALITY_FILE_TYPES
