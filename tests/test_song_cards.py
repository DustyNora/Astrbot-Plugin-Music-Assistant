"""候选卡片的文字折行与取色背景测试（不联网）。"""

from __future__ import annotations

from pathlib import Path

from PIL import Image

from core.song_renderer import CardRenderer

FONT = next(iter(sorted((Path(__file__).resolve().parents[1] / "fonts").glob("*.[ot]tf"))))


class _Config:
    font_path = FONT

    class search_config:  # noqa: D106 - 只用到这一个字段
        cards_per_row = 3


def _renderer() -> CardRenderer:
    return CardRenderer(_Config())  # type: ignore[arg-type]


def test_fit_title_keeps_two_lines_max() -> None:
    renderer = _renderer()
    font = renderer.theme.load_font(str(FONT))
    limit = renderer.theme.card_width - 16
    text = "一首名字特别特别长的歌曲标题用来测试折行与省略号是否正常工作"
    rows = renderer._fit_title(text, font, limit).split("\n")
    assert len(rows) <= 2
    assert rows[-1].endswith("…")
    assert all(font.getlength(row) <= limit for row in rows)


def test_fit_title_short_text_is_untouched() -> None:
    renderer = _renderer()
    font = renderer.theme.load_font(str(FONT))
    assert renderer._fit_title("晴天", font, 204) == "晴天"


def test_canvas_palette_uses_cover_color() -> None:
    renderer = _renderer()
    cover = Image.new("RGB", (60, 60), (200, 40, 40))
    top, bottom = renderer._canvas_palette([{"cover": "a"}], {"a": cover})
    # 红封面的背景应偏暖：红通道明显高于绿蓝
    assert top[0] > top[1] and top[0] > top[2]
    # 且足够亮，卡片与文字仍然清楚
    assert min(top) > 210
    # 渐变方向：顶部近白，底部淡淡的封面色调（上浅下深）
    assert sum(bottom) < sum(top)


def test_canvas_palette_without_cover_is_neutral() -> None:
    renderer = _renderer()
    top, _ = renderer._canvas_palette([{"cover": ""}], {})
    assert max(top) - min(top) <= 2
