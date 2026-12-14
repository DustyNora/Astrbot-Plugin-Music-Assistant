"""内置 LX 音源的离线用例：搜索后端与下载请求头。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from core.platform import KuGouMusic, KuwoMusic, NetEaseMusic, QQMusic  # noqa: F401 - 注册适配器
from core.platform.lx import LxMusic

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
        "trigger_words": [],
        "default_sub_source": "auto",
        "__template_key": name,
    }
    data.update(overrides)
    return SimpleNamespace(**data)


def _defaults(section: str):
    """模拟 PluginConfig._template_defaults：schema 里各平台的默认项。"""
    assert section == "platforms"
    return [_item(name, priority=index + 2).__dict__ for index, name in enumerate(PLATFORMS)]


def _lx_config(tmp_path: Path, *, sparse: bool = True) -> SimpleNamespace:
    """只启用内置音源的配置，官方音源一律关闭。

    与真实配置一致：禁用的平台不在 players 里，只留在 platforms 表中。
    sparse 为真时模拟旧配置：表里只有 __template_key 与 enable，其余字段
    要靠 schema 默认值补齐。
    """
    platforms = [
        {"__template_key": name, "enable": False}
        if sparse
        else _item(name).__dict__
        for name in PLATFORMS
    ]
    return SimpleNamespace(
        players=SimpleNamespace(
            lx=_item("lx", enable=True, priority=1, quality="flac")
        ),
        platforms=platforms,
        temp_dir=tmp_path,
        _template_defaults=_defaults,
    )


def _player_config(tmp_path: Path, name: str) -> SimpleNamespace:
    """直接构造某个官方适配器用的配置（players 里只有它自己）。"""
    return SimpleNamespace(
        players=SimpleNamespace(**{name: _item(name)}),
        platforms=[],
        temp_dir=tmp_path,
    )


def test_lx_searches_disabled_platforms(tmp_path: Path):
    """官方音源的 enable 只控制账号参与，不能挡住内置音源的搜索。"""
    lx = LxMusic(_lx_config(tmp_path))

    for name, expected in (
        ("netease", NetEaseMusic),
        ("qqmusic", QQMusic),
        ("kugou", KuGouMusic),
        ("kuwo", KuwoMusic),
    ):
        assert isinstance(lx._backend(name), expected), name


def test_lx_backend_fills_missing_config_keys(tmp_path: Path):
    """旧配置缺字段时用 schema 默认值兜底，后端仍要能构造出来。"""
    backend = LxMusic(_lx_config(tmp_path, sparse=True))._backend("netease")

    assert backend is not None
    assert backend.platform_cfg.cookies == ""
    assert backend.platform_cfg.quality == "lossless"


def test_lx_backend_uses_platform_settings(tmp_path: Path):
    """禁用状态下也要把 Cookie 等账号信息带给后端，登录后才能拿会员音质。"""
    cfg = _lx_config(tmp_path, sparse=False)
    cfg.platforms[0]["cookies"] = "MUSIC_U=abc; __csrf=def"

    backend = LxMusic(cfg)._backend("netease")
    assert backend is not None
    assert backend.platform_cfg.cookies.startswith("MUSIC_U=")


def test_download_headers_add_cdn_referer(tmp_path: Path):
    """音频 CDN 需要来源页，否则 126.net 之类会直接 403。"""
    player = KuwoMusic(_player_config(tmp_path, "kuwo"))

    headers = player._download_headers("https://m801.music.126.net/2026/x.mp3")
    assert headers["Referer"] == "https://music.163.com/"
    assert headers["Origin"] == "https://music.163.com"

    other = player._download_headers("https://example.com/x.mp3")
    assert "Referer" not in other
