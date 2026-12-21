"""性能机制回归守卫：防止渲染/缓存/会话清理退回高复杂度写法（不联网）。"""

from __future__ import annotations

import io
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from core import song_renderer as song_renderer_module
from core import utils as utils_module
from core.lyrics_renderer import LyricsContent, LyricsRenderer
from core.model import Platform
from core.platform.base import BaseMusicPlayer
from core.sender import MusicSender
from core.song_renderer import CardRenderer

FONT = next(iter(sorted((Path(__file__).resolve().parents[1] / "fonts").glob("*.[ot]tf"))))
LYRICS_CANVAS_PIXELS = 900 * 1200


class _CardConfig:
    font_path = FONT

    class search_config:  # noqa: D106 - 只用到这一个字段
        cards_per_row = 3


def _lyrics_renderer() -> LyricsRenderer:
    return LyricsRenderer(FONT)


def _sample_content(cover: Image.Image) -> LyricsContent:
    lines = "\n".join(
        f"[00:{index:02d}.00] 纸飞机掠过窗前把午后折成纸船第{index}行歌词" for index in range(20)
    )
    credits, body = LyricsRenderer.parse_lyrics(
        "[00:00.00] 作词 : 示例歌手\n[00:00.00] 作曲 : 示例歌手\n" + lines
    )
    return LyricsContent(
        lyrics="",
        title="测试之歌",
        artist="示例歌手",
        platform="网易云",
        duration="4:29",
        cover=cover,
        credits=credits,
        body=body,
        comment="这是一段用于占位测试的热门评论文本，重复几次以覆盖折行与截断。" * 3,
        comment_nickname="网易云用户",
        comment_likes=12000,
        quality="lossless",
        ratio="portrait",
    )


def test_lyrics_render_blurs_only_small_layers(monkeypatch) -> None:
    """柔光与投影只在局部/缩小的图层上模糊，不能整张画布做高斯模糊。"""
    cover = Image.new("RGB", (600, 600), (60, 120, 180))
    areas: list[int] = []
    original_filter = Image.Image.filter

    def spy_filter(image_self, filter_obj, *args, **kwargs):
        if filter_obj.__class__.__name__ == "GaussianBlur":
            areas.append(image_self.width * image_self.height)
        return original_filter(image_self, filter_obj, *args, **kwargs)

    monkeypatch.setattr(Image.Image, "filter", spy_filter)
    data = _lyrics_renderer().render(_sample_content(cover))
    assert data[:2] == b"\xff\xd8"
    assert areas, "渲染应产生柔光/投影模糊"
    assert max(areas) < LYRICS_CANVAS_PIXELS * 0.15
    assert sum(areas) < LYRICS_CANVAS_PIXELS * 0.4


def test_lyrics_render_does_not_change_output_on_repeat() -> None:
    """同样的内容重复渲染结果稳定（缓存/字体复用不能污染输出）。"""
    cover = Image.new("RGB", (320, 320), (200, 60, 80))
    renderer = _lyrics_renderer()
    content = _sample_content(cover)
    first = renderer.render(content)
    second = renderer.render(content)
    assert first == second


def test_card_render_dominant_color_cached_per_cover(monkeypatch) -> None:
    """同一次列表渲染里，每张封面只取色一次，而不是底色/画布/徽章各算一遍。"""
    calls: list[int] = []

    def fake_dominant(image):
        calls.append(1)
        return (120, 90, 200)

    monkeypatch.setattr(song_renderer_module, "dominant_color", fake_dominant)
    monkeypatch.setattr(utils_module, "dominant_color", fake_dominant)
    renderer = CardRenderer(_CardConfig())  # type: ignore[arg-type]
    covers = [Image.new("RGB", (600, 600), (30 * i, 90, 160)) for i in range(10)]
    media = [
        {
            "cover": f"u{i}",
            "title": f"歌曲标题第{i}首",
            "author": "歌手 · 网易云",
            "duration": "3:45",
            "play": 0,
            "quality": "lossless",
        }
        for i in range(10)
    ]
    cover_map = {f"u{i}": covers[i] for i in range(10)}
    data = renderer._render_list_sync(media, cover_map, 80)
    assert data[:2] == b"\xff\xd8"
    assert len(calls) == len(covers)


class _MonoFont:
    """按字符数计算宽度的假字体，用来统计测量次数。"""

    def __init__(self) -> None:
        self.calls = 0

    def getlength(self, text: str) -> float:
        self.calls += 1
        return float(len(text) * 10)


def test_fit_title_measurements_stay_logarithmic() -> None:
    renderer = CardRenderer(_CardConfig())  # type: ignore[arg-type]
    font = _MonoFont()
    title = "一首名字特别特别长的歌曲标题用来测试折行与省略号是否正常工作" * 2
    result = renderer._fit_title(title, font, limit=120, lines=2)  # type: ignore[arg-type]
    rows = result.split("\n")
    assert len(rows) == 2
    assert all(len(row) <= 12 for row in rows)
    assert rows[-1].endswith("…")
    # 旧实现逐字回退会调用 80+ 次；二分查找 + 末行合并省略号应在 20 次以内
    assert font.calls < 20


def test_ellipsis_truncates_to_width() -> None:
    renderer = CardRenderer(_CardConfig())  # type: ignore[arg-type]
    font = _MonoFont()
    assert renderer._ellipsis("占位", font, 50) == "占位"  # type: ignore[arg-type]
    assert renderer._ellipsis("abcdefghij", font, 50) == "abcd…"  # type: ignore[arg-type]


def test_decode_cover_limits_max_side() -> None:
    src = Image.new("RGB", (1600, 900), (20, 40, 60))
    buffer = io.BytesIO()
    src.save(buffer, format="JPEG", quality=85)
    decoded = MusicSender._decode_cover(buffer.getvalue())
    assert decoded.mode == "RGB"
    assert max(decoded.size) <= MusicSender.COVER_MAX_SIDE
    assert decoded.width > decoded.height


class _StubPlayer(BaseMusicPlayer):
    platform = Platform(name="stub", display_name="Stub")

    async def fetch_songs(self, keyword, **kwargs):  # pragma: no cover
        return []

    async def fetch_extra(self, song, **kwargs):  # pragma: no cover
        return song

    async def fetch_lyrics(self, song, **kwargs):  # pragma: no cover
        return ""

    async def fetch_comments(self, song, **kwargs):  # pragma: no cover
        return []


def test_audio_cache_prune_respects_total_bytes(tmp_path: Path) -> None:
    """按体积清理时不能因为 pop(0) 跳项而留下超限文件。"""
    cache_dir = tmp_path / "audio_cache"
    cache_dir.mkdir()
    files = []
    for index in range(5):
        path = cache_dir / f"audio_stub_{index}.mp3"
        path.write_bytes(b"x" * 100)
        stamp = 1_700_000_000 + index
        os.utime(path, (stamp, stamp))
        files.append(path)

    player = _StubPlayer.__new__(_StubPlayer)
    player.AUDIO_CACHE_MAX_FILES = 100
    player.AUDIO_CACHE_MAX_BYTES = 250
    player._prune_audio_cache(cache_dir)

    remaining = sorted(path.name for path in cache_dir.glob("audio_*"))
    assert remaining == [files[3].name, files[4].name]


def test_audio_cache_lookup_uses_sanitized_song_id(tmp_path: Path) -> None:
    cache_dir = tmp_path / "audio_cache"
    cache_dir.mkdir()
    player = _StubPlayer.__new__(_StubPlayer)
    player.platform = SimpleNamespace(name="stub")
    song = SimpleNamespace(id="dir/sub", audio_url="https://example.com/a.mp3")
    name = player._audio_cache_name(song, ".flac")  # type: ignore[arg-type]
    (cache_dir / name).write_bytes(b"fLaC")
    assert player._audio_cache_lookup(song, cache_dir) == cache_dir / name  # type: ignore[arg-type]


def test_lyrics_render_wraps_comment_once(monkeypatch) -> None:
    """高度估算与正式绘制共用折行结果，热评只排版一次。"""
    renderer = _lyrics_renderer()
    calls: list[int] = []
    original = renderer._comment_rows

    def spy(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(renderer, "_comment_rows", spy)
    data = renderer.render(_sample_content(Image.new("RGB", (320, 320), (30, 60, 90))))
    assert data[:2] == b"\xff\xd8"
    assert len(calls) == 1


def test_lyrics_render_reuses_glow_and_cover_masks() -> None:
    """柔光遮罩与封面圆角遮罩按尺寸缓存复用，重复渲染不重新绘制。"""
    renderer = _lyrics_renderer()
    content = _sample_content(Image.new("RGB", (320, 320), (60, 120, 180)))
    renderer.render(content)
    cover_mask = next(iter(renderer._cover_masks.values()))
    glow_mask = next(iter(renderer._glow_masks.values()))
    assert glow_mask.size == (900, 1200)
    renderer.render(content)
    assert len(renderer._glow_masks) == 1
    assert next(iter(renderer._cover_masks.values())) is cover_mask
    # 缓存的柔光遮罩是放大后的整幅 L 图，最多保留两张（竖图 + 横图）
    renderer.render(content, ratio="landscape")
    renderer.render(content, ratio="square")
    assert len(renderer._glow_masks) <= 2


def test_lyrics_render_uses_grayscale_blur_layers(monkeypatch) -> None:
    """柔光与投影都在单通道 L 图层上模糊，避免 RGBA 缩放的预乘转换。"""
    modes: list[str] = []
    original_filter = Image.Image.filter

    def spy_filter(image_self, filter_obj, *args, **kwargs):
        if filter_obj.__class__.__name__ == "GaussianBlur":
            modes.append(image_self.mode)
        return original_filter(image_self, filter_obj, *args, **kwargs)

    monkeypatch.setattr(Image.Image, "filter", spy_filter)
    data = _lyrics_renderer().render(
        _sample_content(Image.new("RGB", (320, 320), (60, 120, 180)))
    )
    assert data[:2] == b"\xff\xd8"
    assert modes and set(modes) == {"L"}


def test_lyrics_render_nearest_gradient_and_plain_jpeg(monkeypatch) -> None:
    """竖向渐变用 NEAREST 复制行；JPEG 编码不启用耗时数倍的 optimize。"""
    resamples: list[object] = []
    save_kwargs: dict = {}
    original_resize = Image.Image.resize
    original_save = Image.Image.save

    def spy_resize(image_self, size, *args, **kwargs):
        resample = args[0] if args else kwargs.get("resample")
        if image_self.width == 1:
            resamples.append(resample)
        return original_resize(image_self, size, *args, **kwargs)

    def spy_save(image_self, fp, *args, **kwargs):
        if kwargs.get("format") == "JPEG":
            save_kwargs.update(kwargs)
        return original_save(image_self, fp, *args, **kwargs)

    monkeypatch.setattr(Image.Image, "resize", spy_resize)
    monkeypatch.setattr(Image.Image, "save", spy_save)
    _lyrics_renderer().render(
        _sample_content(Image.new("RGB", (320, 320), (60, 120, 180)))
    )
    assert resamples == [Image.Resampling.NEAREST]
    assert not save_kwargs.get("optimize")


def test_card_render_uses_integer_reduce_for_covers(monkeypatch) -> None:
    """列表封面 600→220 先整数倍 reduce 到 300，再补齐到 220。"""
    factors: list[int] = []
    original_reduce = Image.Image.reduce

    def spy_reduce(image_self, factor):
        factors.append(factor)
        return original_reduce(image_self, factor)

    monkeypatch.setattr(Image.Image, "reduce", spy_reduce)
    renderer = CardRenderer(_CardConfig())  # type: ignore[arg-type]
    covers = [Image.new("RGB", (600, 600), (30 * i, 90, 160)) for i in range(10)]
    media = [
        {
            "cover": f"u{i}",
            "title": "测试之歌",
            "author": "示例歌手",
            "duration": "3:45",
            "play": 0,
            "quality": "lossless",
        }
        for i in range(10)
    ]
    data = renderer._render_list_sync(
        media, {f"u{i}": covers[i] for i in range(10)}, 80
    )
    assert data[:2] == b"\xff\xd8"
    assert len(factors) >= len(covers)
    assert set(factors) == {2}


def test_fast_resize_returns_reduced_image_for_exact_ratio(monkeypatch) -> None:
    calls: list[int] = []
    original_reduce = Image.Image.reduce

    def spy_reduce(image_self, factor):
        calls.append(factor)
        return original_reduce(image_self, factor)

    monkeypatch.setattr(Image.Image, "reduce", spy_reduce)
    source = Image.new("RGB", (600, 600), (20, 40, 60))
    out = utils_module.fast_resize(source, (300, 300))
    assert out.size == (300, 300)
    assert calls == [2]


def test_card_renderer_reuses_loaded_font(monkeypatch) -> None:
    """卡片渲染器缓存字体对象，重复渲染不再每次从磁盘解析字体文件。"""
    loads: list[int] = []
    original = song_renderer_module.ImageFont.truetype

    def spy(*args, **kwargs):
        loads.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(song_renderer_module.ImageFont, "truetype", spy)
    renderer = CardRenderer(_CardConfig())  # type: ignore[arg-type]
    covers = [Image.new("RGB", (600, 600), (40, 80, 120))]
    media = [
        {
            "cover": "u0",
            "title": "测试之歌",
            "author": "示例歌手",
            "duration": "3:45",
            "play": 0,
            "quality": "lossless",
        }
    ]
    renderer._render_list_sync(media, {"u0": covers[0]}, 80)
    renderer._render_list_sync(media, {"u0": covers[0]}, 80)
    assert len(loads) == 1


def test_clear_selection_drops_tracked_message_id() -> None:
    sender = MusicSender.__new__(MusicSender)
    event = SimpleNamespace(unified_msg_origin="origin", get_sender_id=lambda: "user")
    key = MusicSender.selection_key(event)  # type: ignore[arg-type]
    sender._selection_active = {key: "sel"}
    sender._selection_message_ids = {key: "msg-1"}
    sender._selection_contexts = {"sel": {"event": event, "handled": False}}
    sender._selection_timers = {}
    sender._clear_selection(event, "sel")  # type: ignore[arg-type]
    assert key not in sender._selection_active
    assert key not in sender._selection_message_ids
    assert "sel" not in sender._selection_contexts
