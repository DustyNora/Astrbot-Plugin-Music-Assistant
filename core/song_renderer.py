import asyncio
import colorsys
import html
import re
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from astrbot.api import logger

from .config import PluginConfig
from .model import Song
from .utils import (
    QUALITY_CHIP_LABELS,
    dominant_color,
    draw_quality_chip,
    fast_resize,
    quality_chip_size,
    song_platform_label,
    tint_from,
    vivid_accent,
)

_HTML_TAG_RE = re.compile(r"</?[A-Za-z][^>]*>")


class CardTheme:
    card_width: int = 220
    card_height: int = 300
    thumb_height: int = 220
    margin: int = 16
    corner_radius: int = 10
    font_size: int = 16
    card_bg: str = "#ffffff"
    canvas_bg: str = "#f5f5f5"
    title_color: str = "#000000"
    sub_text_color: str = "#666666"
    overlay_text_color: str = "#ffffff"
    gradient_height: int = 40
    gradient_max_alpha: int = 180

    def load_font(self, font_path: str) -> ImageFont.FreeTypeFont:
        with Path(font_path).open("rb") as font_file:
            return ImageFont.truetype(font_file, self.font_size)


class CardRenderer:
    def __init__(
        self,
        config: PluginConfig,
        theme: CardTheme | None = None,
    ):
        self.cfg = config
        self.theme = theme or CardTheme()
        self._fonts: dict[tuple[str, int], ImageFont.FreeTypeFont] = {}

    def _load_font(self, font_path: str, size: int) -> ImageFont.FreeTypeFont:
        """按 (路径, 字号) 缓存字体：列表每次只渲染一次，但字体在进程内可复用。"""
        key = (font_path, size)
        font = self._fonts.get(key)
        if font is None:
            with Path(font_path).open("rb") as handle:
                font = ImageFont.truetype(handle, size)
            self._fonts[key] = font
        return font

    def format_count(self, count: int) -> str:
        if count >= 10000:
            return f"{count / 10000:.1f}w"
        if count >= 1000:
            return f"{count / 1000:.1f}k"
        return str(count)

    @staticmethod
    def _trim_with_ellipsis(
        text: str, font: ImageFont.FreeTypeFont, limit: int
    ) -> str:
        """二分查找能放下「前缀 + …」的最长前缀，避免逐字重排文本。"""
        low, high = 0, len(text)
        while low < high:
            mid = (low + high + 1) // 2
            if font.getlength(text[:mid] + "…") <= limit:
                low = mid
            else:
                high = mid - 1
        return text[:low] + "…"

    @classmethod
    def _ellipsis(cls, text: str, font: ImageFont.FreeTypeFont, limit: int) -> str:
        """按像素宽度截断并补省略号。"""
        if font.getlength(text) <= limit:
            return text
        return cls._trim_with_ellipsis(text, font, limit)

    @staticmethod
    def _fit_prefix(
        text: str, font: ImageFont.FreeTypeFont, limit: int
    ) -> int:
        """返回最长且宽度不超过 limit 的前缀长度（至少 1 个字符）。"""
        low, high = 1, len(text)
        while low < high:
            mid = (low + high + 1) // 2
            if font.getlength(text[:mid]) <= limit:
                low = mid
            else:
                high = mid - 1
        return low

    def _fit_title(
        self,
        text: str,
        font: ImageFont.FreeTypeFont,
        limit: int,
        lines: int = 2,
    ) -> str:
        """把标题折成最多两行，多余部分省略。"""
        if not text:
            return ""
        rows: list[str] = []
        rest = text
        trimmed = False
        while rest and len(rows) < lines:
            if font.getlength(rest) <= limit:
                rows.append(rest)
                rest = ""
                break
            if len(rows) == lines - 1:
                # 最后一行仍放不下时，直接把省略号纳入二分查找，
                # 省去先找满宽前缀再回退截断的第二轮测量。
                rows.append(self._trim_with_ellipsis(rest, font, limit))
                rest = ""
                trimmed = True
                break
            cut = self._fit_prefix(rest, font, limit)
            rows.append(rest[:cut])
            rest = rest[cut:]
        if not trimmed and len(rows) > 1 and font.getlength(rows[-1]) < limit * 0.55:
            # 末行只剩一两个字时从上一行借点字，避免出现孤零零的「)」
            tail = rows[-1]
            while (
                len(rows[-2]) > 1
                and font.getlength(tail) < limit * 0.55
            ):
                tail = rows[-2][-1] + tail
                rows[-2] = rows[-2][:-1]
            rows[-1] = tail
        return "\n".join(rows)

    @staticmethod
    def _clean_title(raw_title: str) -> str:
        """Strip HTML tags and unescape entities without invoking a DOM parser."""
        return html.unescape(_HTML_TAG_RE.sub("", raw_title))

    @staticmethod
    def _build_overlay(theme: CardTheme) -> Image.Image:
        """Build the bottom alpha-gradient overlay shared across cards in one render."""
        alpha_strip = bytes(
            int(theme.gradient_max_alpha * (y / theme.gradient_height))
            for y in range(theme.gradient_height)
        )
        alpha_gradient = Image.frombytes(
            "L", (1, theme.gradient_height), alpha_strip
        ).resize((theme.card_width, theme.gradient_height), Image.Resampling.NEAREST)
        overlay = Image.new(
            "RGBA",
            (theme.card_width, theme.gradient_height),
            color=(0, 0, 0, 255),
        )
        overlay.putalpha(alpha_gradient)
        return overlay

    @staticmethod
    def _build_card_mask(theme: CardTheme) -> Image.Image:
        """Build the rounded-rectangle alpha mask shared across cards in one render."""
        mask = Image.new("L", (theme.card_width, theme.card_height), 0)
        mask_draw = ImageDraw.Draw(mask)
        mask_draw.rounded_rectangle(
            (0, 0, theme.card_width, theme.card_height),
            radius=theme.corner_radius,
            fill=255,
        )
        return mask

    def _card_bg(
        self,
        cover: Image.Image | None,
        color_cache: dict[int, tuple[int, int, int]] | None = None,
    ) -> tuple[int, int, int]:
        """卡片底色：白底轻混一点封面主色，和背景呼应。"""
        base = (255, 255, 255)
        if cover is None:
            return base
        red, green, blue = self._dominant(cover, color_cache)
        tint = tint_from(red, green, blue, sat_cap=0.12)
        return tuple(int(base[i] + (tint[i] - base[i]) * 0.55) for i in range(3))  # type: ignore[return-value]

    def _draw_card_sync(
        self,
        media: dict,
        index: int,
        cover_map: dict[str, Image.Image],
        font: ImageFont.FreeTypeFont,
        overlay: Image.Image,
        mask: Image.Image,
        color_cache: dict[int, tuple[int, int, int]] | None = None,
    ) -> Image.Image:
        theme = self.theme
        try:
            pic_url = str(media.get("cover") or media.get("pic") or "")
            source = cover_map.get(pic_url)
            thumb = source
            card = Image.new(
                "RGBA",
                (theme.card_width, theme.card_height),
                self._card_bg(source, color_cache),
            )
            draw = ImageDraw.Draw(card)

            if thumb is None:
                thumb = Image.new(
                    "RGB",
                    (theme.card_width, theme.thumb_height),
                    "#e5e5e5",
                )
            elif thumb.size != (theme.card_width, theme.thumb_height):
                # 封面缩到 220 宽：整数倍先 reduce 再补齐，非整数倍才走滤波缩放
                thumb = fast_resize(
                    thumb, (theme.card_width, theme.thumb_height)
                )
            card.paste(thumb, (0, 0))

            card.paste(
                overlay,
                (0, theme.thumb_height - theme.gradient_height),
                overlay,
            )

            # 音质徽章与时长成组放在封面底部右侧：时长在左、徽章在右，
            # 三者共用同一条中轴线（anchor="lm"），避免高低错落
            quality = QUALITY_CHIP_LABELS.get(str(media.get("quality") or ""))
            duration = str(media.get("duration") or "")
            duration_w = int(font.getlength(duration)) if duration else 0
            chip_size = quality_chip_size(quality, font) if quality else (0, 0)
            gap = 6
            total = duration_w
            if quality:
                total += (gap + chip_size[0]) if duration else chip_size[0]
            group_left = theme.card_width - 8 - total
            # 中轴线按徽章高度算（徽章是整组最高的元素）：
            # 底部留 8px 边距，保证胶囊不会压过封面下缘
            center_y = theme.thumb_height - (font.size + 10) // 2 - 8
            plays = int(media.get("play", 0) or 0)
            if plays:
                draw.text(
                    (8, center_y),
                    self.format_count(plays),
                    font=font,
                    fill=theme.overlay_text_color,
                    anchor="lm",
                )
            if duration:
                draw.text(
                    (group_left, center_y),
                    duration,
                    font=font,
                    fill=theme.overlay_text_color,
                    anchor="lm",
                )
            if quality:
                chip_y = center_y - chip_size[1] // 2
                chip_x = group_left + duration_w + gap if duration else group_left
                # 徽章颜色跟随封面强调色（暗底用亮色变体），与歌词卡同一设计语言
                draw_quality_chip(
                    card,
                    quality,
                    (chip_x, chip_y),
                    font,
                    accent=vivid_accent(
                    self._dominant(source or thumb, color_cache), dark_bg=True
                ),
                )

            title_limit = theme.card_width - 16
            raw_title = self._clean_title(str(media.get("title") or ""))
            draw.multiline_text(
                (8, theme.thumb_height + 8),
                self._fit_title(raw_title, font, title_limit),
                font=font,
                fill=theme.title_color,
                spacing=5,
            )

            index_text = str(index)
            draw.text(
                (
                    theme.card_width - 8 - int(font.getlength(index_text)),
                    theme.card_height - 26,
                ),
                index_text,
                font=font,
                fill=theme.sub_text_color,
            )
            author_limit = (
                theme.card_width - 24 - int(font.getlength(index_text))
            )
            draw.text(
                (8, theme.card_height - 26),
                self._ellipsis(self._build_author_text(media), font, author_limit),
                font=font,
                fill=theme.sub_text_color,
            )

            card.putalpha(mask)
            return card

        except Exception as exc:
            logger.error(f"render card failed: {exc}")
            return Image.new(
                "RGBA",
                (theme.card_width, theme.card_height),
                theme.card_bg,
            )

    @staticmethod
    def _dominant(
        image: Image.Image,
        cache: dict[int, tuple[int, int, int]] | None = None,
    ) -> tuple[int, int, int]:
        """取一张封面最有代表性的主色（量化色块中挑最鲜艳的一簇）。

        同一次渲染里同一张封面会被底色、画布调色和音质徽章各取一次色，
        传入 ``cache`` 可复用结果，避免重复缩放与量化。
        """
        if cache is None:
            return dominant_color(image)
        key = id(image)
        color = cache.get(key)
        if color is None:
            color = dominant_color(image)
            cache[key] = color
        return color

    def _canvas_palette(
        self,
        media_list: list,
        cover_map: dict[str, Image.Image],
        color_cache: dict[int, tuple[int, int, int]] | None = None,
    ) -> tuple[tuple[int, int, int], tuple[int, int, int]]:
        """用候选歌曲的封面混出背景渐变：顶部近乎白，底部淡淡的封面色调。"""
        colors = []
        for media in media_list:
            image = cover_map.get(str(media.get("cover") or media.get("pic") or ""))
            if image is not None:
                colors.append(self._dominant(image, color_cache))
        if not colors:
            return (246, 246, 247), (239, 240, 242)

        red = sum(color[0] for color in colors) / len(colors)
        green = sum(color[1] for color in colors) / len(colors)
        blue = sum(color[2] for color in colors) / len(colors)
        top = tint_from(int(red), int(green), int(blue), sat_cap=0.14)
        hue, sat, _val = colorsys.rgb_to_hsv(
            top[0] / 255, top[1] / 255, top[2] / 255
        )
        bottom = colorsys.hsv_to_rgb(hue, min(sat * 1.5, 0.26), 0.90)
        bottom = tuple(int(channel * 255) for channel in bottom)
        return top, bottom  # type: ignore[return-value]

    @staticmethod
    def _gradient(
        width: int, height: int, top: tuple, bottom: tuple
    ) -> Image.Image:
        """竖向渐变底色，按行生成后整体放大，避免逐像素循环。"""
        strip = bytearray(height * 3)
        for y in range(height):
            ratio = y / max(height - 1, 1)
            offset = y * 3
            for channel in range(3):
                strip[offset + channel] = int(
                    top[channel] + (bottom[channel] - top[channel]) * ratio
                )
        return Image.frombytes("RGB", (1, height), bytes(strip)).resize(
            (width, height), Image.Resampling.NEAREST
        )

    def _render_list_sync(
        self,
        media_list: list,
        cover_map: dict[str, Image.Image],
        jpeg_quality: int,
    ) -> bytes:
        theme = self.theme
        font = self._load_font(str(self.cfg.font_path), theme.font_size)
        overlay = self._build_overlay(theme)
        mask = self._build_card_mask(theme)

        per_row = max(1, self.cfg.search_config.cards_per_row)
        num_rows = max(1, (len(media_list) + per_row - 1) // per_row)
        color_cache: dict[int, tuple[int, int, int]] = {}
        total_width = per_row * theme.card_width + (per_row + 1) * theme.margin
        row_height = theme.card_height + 2 * theme.margin
        total_height = num_rows * row_height

        top, bottom = self._canvas_palette(media_list, cover_map, color_cache)
        canvas = self._gradient(total_width, total_height, top, bottom)
        for i, media in enumerate(media_list):
            card = self._draw_card_sync(
                media,
                index=i + 1,
                cover_map=cover_map,
                font=font,
                overlay=overlay,
                mask=mask,
                color_cache=color_cache,
            )
            row_idx, col_idx = divmod(i, per_row)
            x = theme.margin + col_idx * (theme.card_width + theme.margin)
            y = row_idx * row_height + theme.margin
            canvas.paste(card, (x, y), card)

        buffer = BytesIO()
        canvas.save(buffer, format="JPEG", quality=jpeg_quality)
        return buffer.getvalue()

    async def render_list_image(
        self,
        media_list: list,
        cover_map: dict[str, Image.Image],
        jpeg_quality: int = 80,
    ) -> bytes:
        return await asyncio.to_thread(
            self._render_list_sync,
            media_list,
            cover_map,
            jpeg_quality,
        )

    async def render_song_list_image(
        self,
        songs: list[Song],
        cover_map: dict[str, Image.Image],
        jpeg_quality: int = 80,
    ) -> bytes:
        media_list = []
        for song in songs:
            label = song_platform_label(song)
            author = str(song.artists or "").strip()
            if label:
                author = f"{author} · {label}" if author else label
            media_list.append(
                {
                    "cover": song.cover_url,
                    "title": song.name,
                    "author": author,
                    "duration": self._format_duration(song.duration),
                    "play": 0,
                    "quality": self._song_quality_label(song),
                }
            )
        return await self.render_list_image(
            media_list, cover_map, jpeg_quality=jpeg_quality
        )

    def _song_quality_label(self, song: Song) -> str:
        """取该歌曲所属音源配置的解析音质，用作卡片徽章。"""
        node = getattr(self.cfg.players, str(song.source or ""), None)
        raw = str(getattr(node, "quality", "") or "")
        return raw

    @staticmethod
    def _build_author_text(media: dict) -> str:
        return str(media.get("author") or "").strip() or "-"

    @staticmethod
    def _format_duration(duration_ms: int | None) -> str:
        if not duration_ms:
            return "0:00"
        duration = duration_ms // 1000
        minutes = duration // 60
        seconds = duration % 60
        return f"{minutes}:{seconds:02d}"
