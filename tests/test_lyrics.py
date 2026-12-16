"""歌词卡片的解析与渲染测试（不联网）。"""

from __future__ import annotations

from pathlib import Path

import pytest
from PIL import Image

from core.lyrics_renderer import (
    LyricsContent,
    LyricsRenderer,
    LyricsTheme,
    normalize_background_mode,
)

FONT = next(iter(sorted((Path(__file__).resolve().parents[1] / "fonts").glob("*.[ot]tf"))))

SAMPLE = """[ti:测试之歌]
[ar:示例歌手]
[by:someone]
[00:00.00] 作词 : 示例歌手
[00:01.00] 作曲 : 示例歌手
[00:02.00]
[00:12.00][01:12.00] 纸飞机掠过窗前
[00:19.00] 把午后折成纸船
"""


def test_parse_drops_lrc_marks_and_keeps_credits() -> None:
    credits, body = LyricsRenderer.parse_lyrics(SAMPLE)
    assert credits == ["作词 示例歌手", "作曲 示例歌手"]
    assert body == ["纸飞机掠过窗前", "把午后折成纸船"]
    # 元信息与时间戳不能漏进正文
    joined = "\n".join(body)
    for mark in ("[ti:", "[ar:", "[by:", "[00:"):
        assert mark not in joined


def test_parse_collapses_blank_lines() -> None:
    credits, body = LyricsRenderer.parse_lyrics("\n\n[00:01.00]甲\n\n\n[00:02.00]乙\n\n")
    assert credits == []
    assert body == ["甲", "", "乙"]


def test_parse_handles_empty_input() -> None:
    assert LyricsRenderer.parse_lyrics("") == ([], [])


def test_wrap_keeps_lines_within_width() -> None:
    renderer = LyricsRenderer(FONT)
    font = renderer._font(30)
    limit = 300
    pieces = renderer._wrap("这是一句很长的歌词用来测试自动折行是否正常工作" * 3, limit, font)
    assert len(pieces) > 1
    assert all(font.getlength(piece) <= limit for piece in pieces)


def test_render_returns_jpeg() -> None:
    renderer = LyricsRenderer(FONT)
    credits, body = LyricsRenderer.parse_lyrics(SAMPLE)
    data = renderer.render(LyricsContent(lyrics=SAMPLE, title="测试之歌", artist="示例歌手", credits=credits, body=body))
    assert data[:2] == b"\xff\xd8"
    with Image.open(__import__("io").BytesIO(data)) as image:
        assert image.width == LyricsTheme().width
        assert image.height > 200


def test_render_rejects_empty_lyrics() -> None:
    renderer = LyricsRenderer(FONT)
    with pytest.raises(ValueError):
        renderer.render(LyricsContent(lyrics=""))


def test_blank_cover_falls_back_to_neutral_tint() -> None:
    tint, accent, bottom = LyricsRenderer._palette(None)
    assert sum(tint) > 640  # 足够亮，正文对比度不会被压掉
    assert sum(accent) < 400
    assert sum(bottom) < sum(tint)  # 上浅下深，有层次


def test_palette_follows_cover_hue() -> None:
    """彩色封面要能带出颜色，底色比顶色深。"""
    cover = Image.new("RGB", (64, 64), (70, 130, 180))  # 钢青色
    tint, accent, bottom = LyricsRenderer._palette(cover)
    assert max(tint) - min(tint) > 8  # 背景带色相，不再是死白
    assert accent != (86, 95, 112)  # 彩色封面走同色相强调色
    assert sum(bottom) < sum(tint)


def test_render_draws_quality_chip() -> None:
    """带音质时封面左上角出现徽章，卡片仍是合法 JPEG。"""
    renderer = LyricsRenderer(FONT)
    credits, body = LyricsRenderer.parse_lyrics(SAMPLE)
    cover = Image.new("RGB", (64, 64), (30, 30, 30))
    data = renderer.render(
        LyricsContent(
            lyrics=SAMPLE,
            title="测试之歌",
            credits=credits,
            body=body,
            cover=cover,
            quality="flac",
        )
    )
    assert data[:2] == b"\xff\xd8"


def test_render_merges_comment_into_card() -> None:
    """带热评时卡片更高，且仍能正常生成 JPEG。"""
    renderer = LyricsRenderer(FONT)
    credits, body = LyricsRenderer.parse_lyrics(SAMPLE)
    no_comment = renderer.render(
        LyricsContent(lyrics=SAMPLE, title="测试之歌", credits=credits, body=body)
    )
    with_comment = renderer.render(
        LyricsContent(
            lyrics=SAMPLE,
            title="测试之歌",
            credits=credits,
            body=body,
            comment="青春就像一场大雨，淋湿了也要往前走。",
        )
    )
    assert no_comment[:2] == b"\xff\xd8"
    assert with_comment[:2] == b"\xff\xd8"
    import io

    with Image.open(io.BytesIO(no_comment)) as a, Image.open(io.BytesIO(with_comment)) as b:
        assert b.height > a.height  # 热评撑高了卡片


def test_background_mode_normalization() -> None:
    assert normalize_background_mode(None) == "dynamic"
    assert normalize_background_mode("dynamic") == "dynamic"
    assert normalize_background_mode("动态取色") == "dynamic"
    assert normalize_background_mode("blur") == "blur"
    assert normalize_background_mode("封面模糊") == "blur"
    assert normalize_background_mode("unknown") == "dynamic"


def test_render_blur_background_differs_and_stays_readable() -> None:
    """封面模糊背景不是纯色渐变，且蒙层提亮后仍能保证深色正文可读。"""
    import io

    renderer = LyricsRenderer(FONT)
    credits, body = LyricsRenderer.parse_lyrics(SAMPLE)
    cover = Image.new("RGB", (160, 160), (18, 36, 72))
    content = LyricsContent(
        lyrics=SAMPLE, title="测试之歌", credits=credits, body=body, cover=cover
    )
    dynamic = renderer.render(content, background="dynamic")
    blurred = renderer.render(content, background="blur")
    assert dynamic[:2] == b"\xff\xd8"
    assert blurred[:2] == b"\xff\xd8"
    with Image.open(io.BytesIO(dynamic)) as a, Image.open(io.BytesIO(blurred)) as b:
        assert b.size == a.size
        point = (a.width - 4, 4)
        assert a.getpixel(point) != b.getpixel(point)
        assert sum(b.getpixel(point)) > 380


def test_render_blur_without_cover_falls_back_to_dynamic() -> None:
    import io

    renderer = LyricsRenderer(FONT)
    credits, body = LyricsRenderer.parse_lyrics(SAMPLE)
    content = LyricsContent(lyrics=SAMPLE, title="测试之歌", credits=credits, body=body)
    dynamic = renderer.render(content, background="dynamic")
    blurred = renderer.render(content, background="blur")
    with Image.open(io.BytesIO(dynamic)) as a, Image.open(io.BytesIO(blurred)) as b:
        assert b.size == a.size
        assert a.getpixel((4, 4)) == b.getpixel((4, 4))


def test_draw_lyrics_accepts_background_mode() -> None:
    renderer = LyricsRenderer(FONT)
    cover = Image.new("RGB", (160, 160), (120, 60, 40))
    data = renderer.draw_lyrics(
        SAMPLE,
        title="测试之歌",
        artist="示例歌手",
        cover=cover,
        background="blur",
    )
    assert data[:2] == b"\xff\xd8"
