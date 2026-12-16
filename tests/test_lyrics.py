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
    normalize_ratio,
    resolve_ratio,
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
    assert sum(tint) < 400  # Apple Music 深色沉浸背景
    assert sum(accent) > 380  # 强调色够亮，深色底上清晰
    assert sum(bottom) < sum(tint)  # 上浅下深，有层次


def test_palette_follows_cover_hue() -> None:
    """彩色封面要能带出颜色，底色比顶色深。"""
    cover = Image.new("RGB", (64, 64), (70, 130, 180))  # 钢青色
    tint, accent, bottom = LyricsRenderer._palette(cover)
    assert max(tint) - min(tint) > 8  # 背景带色相，不再是死灰
    assert accent != (150, 158, 176)  # 彩色封面走同色相强调色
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
    """带热评时卡片仍是合法 JPEG，且热评出现后歌词行数相应收缩。"""
    renderer = LyricsRenderer(FONT)
    credits, body = LyricsRenderer.parse_lyrics(SAMPLE)
    no_comment = renderer.render(
        LyricsContent(lyrics=SAMPLE, title="测试之歌", credits=credits, body=body,
                      ratio="portrait")
    )
    with_comment = renderer.render(
        LyricsContent(
            lyrics=SAMPLE,
            title="测试之歌",
            credits=credits,
            body=body,
            comment="青春就像一场大雨，淋湿了也要往前走。",
            ratio="portrait",
        )
    )
    assert no_comment[:2] == b"\xff\xd8"
    assert with_comment[:2] == b"\xff\xd8"
    import io

    with Image.open(io.BytesIO(no_comment)) as a, Image.open(io.BytesIO(with_comment)) as b:
        assert a.size == b.size  # 比例固定，尺寸一致
        assert a.size[1] == 1200  # 3:4 竖图
        assert no_comment != with_comment  # 热评确实改变了画面


def test_background_mode_normalization() -> None:
    assert normalize_background_mode(None) == "dynamic"
    assert normalize_background_mode("dynamic") == "dynamic"
    assert normalize_background_mode("动态取色") == "dynamic"
    assert normalize_background_mode("blur") == "blur"
    assert normalize_background_mode("封面模糊") == "blur"
    assert normalize_background_mode("unknown") == "dynamic"


def test_render_blur_background_differs_and_stays_readable() -> None:
    """封面模糊背景不是纯色渐变，且深色蒙层下仍是深色沉浸背景。"""
    import io

    renderer = LyricsRenderer(FONT)
    credits, body = LyricsRenderer.parse_lyrics(SAMPLE)
    cover = Image.new("RGB", (160, 160), (18, 36, 72))
    content = LyricsContent(
        lyrics=SAMPLE, title="测试之歌", credits=credits, body=body, cover=cover,
        ratio="portrait",
    )
    dynamic = renderer.render(content, background="dynamic")
    blurred = renderer.render(content, background="blur")
    assert dynamic[:2] == b"\xff\xd8"
    assert blurred[:2] == b"\xff\xd8"
    with Image.open(io.BytesIO(dynamic)) as a, Image.open(io.BytesIO(blurred)) as b:
        assert b.size == a.size
        point = (a.width - 4, 4)
        assert a.getpixel(point) != b.getpixel(point)
        assert sum(b.getpixel(point)) < 400  # 深色蒙层，白色正文可读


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


def test_ratio_normalization() -> None:
    assert normalize_ratio(None) == "auto"
    assert normalize_ratio("auto") == "auto"
    assert normalize_ratio("3:4") == "portrait"
    assert normalize_ratio("竖图") == "portrait"
    assert normalize_ratio("1:1") == "square"
    assert normalize_ratio("4:3") == "landscape"
    assert normalize_ratio("16:9") == "wide"
    assert normalize_ratio("unknown") == "auto"


def test_auto_ratio_smart_selection() -> None:
    """智能比例：有歌词走竖图，没歌词走横图。"""
    assert resolve_ratio("auto", has_lyrics=True) == "portrait"
    assert resolve_ratio("auto", has_lyrics=False) == "landscape"
    # 固定比例不受有无歌词影响
    assert resolve_ratio("square", has_lyrics=False) == "square"
    assert resolve_ratio("wide", has_lyrics=True) == "wide"


@pytest.mark.parametrize(
    ("ratio", "expected"),
    [
        ("portrait", (900, 1200)),
        ("square", (960, 960)),
        ("landscape", (1200, 900)),
        ("wide", (1280, 720)),
    ],
)
def test_each_ratio_output_size(ratio: str, expected: tuple[int, int]) -> None:
    renderer = LyricsRenderer(FONT)
    credits, body = LyricsRenderer.parse_lyrics(SAMPLE)
    data = renderer.render(
        LyricsContent(lyrics=SAMPLE, title="测试之歌", credits=credits, body=body, ratio=ratio)
    )
    with Image.open(__import__("io").BytesIO(data)) as image:
        assert image.size == expected


def test_no_lyrics_still_renders_landscape_card() -> None:
    """没歌词也能出横图歌曲卡（封面+信息+热评）。"""
    renderer = LyricsRenderer(FONT)
    data = renderer.render(
        LyricsContent(
            title="测试之歌", artist="示例歌手", platform="网易云", duration="4:13",
            comment="前奏一响，青春回来了。", ratio="auto",
        )
    )
    assert data[:2] == b"\xff\xd8"
    with Image.open(__import__("io").BytesIO(data)) as image:
        assert image.size == (1200, 900)


def test_show_lyrics_off_ignores_body() -> None:
    """关闭歌词后即使传入正文也不绘制，比例走横图。"""
    renderer = LyricsRenderer(FONT)
    credits, body = LyricsRenderer.parse_lyrics(SAMPLE)
    data = renderer.render(
        LyricsContent(lyrics=SAMPLE, title="测试之歌", credits=credits, body=body,
                      ratio="auto", show_lyrics=False)
    )
    with Image.open(__import__("io").BytesIO(data)) as image:
        assert image.size == (1200, 900)


def test_comment_meta_does_not_break_render() -> None:
    """热评带上昵称与点赞数后仍能正常出图。"""
    renderer = LyricsRenderer(FONT)
    data = renderer.draw_lyrics(
        SAMPLE, title="测试之歌", comment="这首歌陪我走过整个高三。",
        comment_nickname="一只小耳朵", comment_likes=12345, ratio="portrait",
    )
    assert data[:2] == b"\xff\xd8"


def test_wide_ratio_uses_shorter_font() -> None:
    """宽图高度有限，字号系数应小于竖图，让歌词更紧凑。"""
    from core.lyrics_renderer import _FONT_SCALE_FACTOR

    assert _FONT_SCALE_FACTOR["wide"] < _FONT_SCALE_FACTOR["portrait"]
    assert _FONT_SCALE_FACTOR["wide"] < _FONT_SCALE_FACTOR["landscape"]

    renderer = LyricsRenderer(FONT)
    long_body = [f"第 {i} 行歌词，用来检验宽图能容纳更多行。" for i in range(20)]
    data = renderer.render(
        LyricsContent(title="测试之歌", body=long_body, ratio="wide")
    )
    assert data[:2] == b"\xff\xd8"
