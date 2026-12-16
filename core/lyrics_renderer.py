"""歌词卡片渲染。

把 LRC 歌词渲染成一张适合在聊天里直接看的卡片：封面 + 歌名 + 歌手 + 正文。
正文左对齐、按宽度折行，作词/作曲这类信息单独降级成小字，LRC 的
``[ti:]`` / ``[ar:]`` / ``[by:]`` 等标记一律丢弃。
"""

from __future__ import annotations

import colorsys
import io
import re
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

from .utils import (
    QUALITY_CHIP_LABELS,
    dominant_color,
    draw_quality_chip,
    quality_chip_size,
    tint_from,
)

# [ti:歌名] / [ar:歌手] / [offset:0] —— 元信息标记，正文里不该出现
_META_RE = re.compile(r"\[(ti|ar|al|au|by|offset|re|ve|length|kana)\s*:[^\]]*\]", re.I)
# [00:12.00] / [0:12.00] / [00:12.345] / [00:12]
_TIME_RE = re.compile(r"\[\d{1,3}:\d{1,2}(?:[.:]\d{1,3})?\]")
_CREDIT_RE = re.compile(
    r"^(作词|作曲|编曲|填词|谱曲|制作人|出品|监制|混音|母带|录音|和声|"
    r"吉他|贝斯|鼓|弦乐|钢琴|演唱|原唱|词|曲)\s*[:：]\s*(.+)$"
)

_JPEG_QUALITY = 90
_MAX_LINES = 56

# 歌词卡片背景模式：dynamic 按封面主色生成渐变，blur 把封面虚化作背景
_BACKGROUND_MODE_ALIASES = {
    "dynamic": "dynamic",
    "color": "dynamic",
    "动态取色": "dynamic",
    "blur": "blur",
    "cover_blur": "blur",
    "cover": "blur",
    "封面模糊": "blur",
}


def normalize_background_mode(mode: str | None) -> str:
    """把配置里的背景模式归一到 dynamic / blur，未知值回退动态取色。"""
    key = str(mode or "").strip().lower()
    return _BACKGROUND_MODE_ALIASES.get(key, "dynamic")

# 随包字体缺失时的兜底，优先用系统里的黑体
_FALLBACK_FONTS = (
    "/System/Library/Fonts/PingFang.ttc",
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/Deng.ttf",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
)


def _hex(color: tuple[int, int, int]) -> str:
    return "#{:02x}{:02x}{:02x}".format(*color)


@dataclass(slots=True)
class LyricsTheme:
    """卡片尺寸与配色，集中在一处方便微调。"""

    width: int = 900
    padding: int = 52
    cover_size: int = 128
    cover_radius: int = 14
    title_size: int = 40
    artist_size: int = 25
    meta_size: int = 21
    body_size: int = 32
    credit_size: int = 24
    line_gap: int = 33
    blank_gap: int = 22
    text: tuple[int, int, int] = (28, 31, 36)
    sub_text: tuple[int, int, int] = (104, 110, 121)
    meta_text: tuple[int, int, int] = (108, 114, 126)
    credit_text: tuple[int, int, int] = (126, 132, 143)
    divider: tuple[int, int, int] = (226, 229, 234)
    background: str = "dynamic"
    # 封面模糊背景的白色蒙层比例：保留封面色调，同时保证深色正文对比度
    blur_scrim: float = 0.62


@dataclass(slots=True)
class LyricsContent:
    """渲染一张歌词卡片需要的全部信息。"""

    lyrics: str
    title: str = ""
    artist: str = ""
    platform: str = ""
    duration: str = ""
    cover: Image.Image | None = None
    credits: list[str] = field(default_factory=list)
    body: list[str] = field(default_factory=list)
    comment: str = ""
    quality: str = ""


class LyricsRenderer:
    """把歌词画成图片。除了字体文件外不依赖插件其它模块。"""

    def __init__(self, font_path: str | Path, theme: LyricsTheme | None = None):
        self.font_path = Path(font_path)
        if not self.font_path.is_file():
            self.font_path = next(
                (Path(item) for item in _FALLBACK_FONTS if Path(item).is_file()),
                self.font_path,
            )
        self.theme = theme or LyricsTheme()
        self._fonts: dict[int, ImageFont.FreeTypeFont] = {}

    # ---------- 字体 ----------

    def _font(self, size: int) -> ImageFont.FreeTypeFont:
        font = self._fonts.get(size)
        if font is None:
            with self.font_path.open("rb") as handle:
                font = ImageFont.truetype(handle, size)
            self._fonts[size] = font
        return font

    # ---------- 解析 ----------

    @staticmethod
    def parse_lyrics(lyrics: str) -> tuple[list[str], list[str]]:
        """拆出「作词/作曲」等署名行与歌词正文，去掉所有 LRC 标记。"""
        credits: list[str] = []
        body: list[str] = []
        for raw in (lyrics or "").replace("\r\n", "\n").replace("\r", "\n").split("\n"):
            line = _META_RE.sub("", raw)
            line = _TIME_RE.sub("", line).strip()
            if not line:
                if body and body[-1] != "":
                    body.append("")
                continue
            credit = _CREDIT_RE.match(line)
            if credit:
                label = f"{credit.group(1)} {credit.group(2).strip()}"
                if label not in credits:
                    credits.append(label)
                continue
            body.append(line)

        while body and body[-1] == "":
            body.pop()
        while body and body[0] == "":
            body.pop(0)
        return credits, body

    @staticmethod
    def _palette(
        cover: Image.Image | None,
    ) -> tuple[tuple[int, int, int], tuple[int, int, int], tuple[int, int, int]]:
        """从封面取（背景顶色，强调色，背景底色）。

        取色在主要色块里挑最鲜艳的一簇，转成低饱和高明度的背景；
        底色由顶色向深处压一档，形成上浅下深的层次，不再是一片白。
        黑白封面走中性冷灰，但也保留同样的明暗层次。
        """
        if cover is None:
            top = (236, 238, 243)
            bottom = tuple(int(channel * 0.88) for channel in top)
            return top, (92, 99, 114), bottom  # type: ignore[return-value]

        red, green, blue = dominant_color(cover)
        # 强调色：同一色相、饱和度更高、明度压到中档，保证小元素可读
        hue, sat, _val = colorsys.rgb_to_hsv(red / 255, green / 255, blue / 255)
        if sat < 0.06:  # 黑白封面不硬上色调，用中性冷色更干净
            accent = (86, 95, 112)
        else:
            accent_rgb = colorsys.hsv_to_rgb(hue, min(max(sat, 0.35), 0.62), 0.52)
            accent = tuple(int(channel * 255) for channel in accent_rgb)
        # 背景：同色相、低饱和、高明度；饱和度上限放宽一点让色相看得出来
        tint = tint_from(red, green, blue, sat_cap=0.20, value=0.93)
        bottom = tuple(int(channel * 0.87) for channel in tint)  # type: ignore[assignment]
        return tint, accent, bottom  # type: ignore[return-value]

    # ---------- 折行 ----------

    def _wrap(self, text: str, limit: int, font: ImageFont.FreeTypeFont) -> list[str]:
        """按像素宽度折行，尽量在空格处断开，中文按字断开。"""
        if not text:
            return [""]
        if font.getlength(text) <= limit:
            return [text]

        lines: list[str] = []
        current = ""
        for char in text:
            candidate = current + char
            if font.getlength(candidate) <= limit:
                current = candidate
                continue
            if char == " " and current:
                lines.append(current)
                current = ""
                continue
            # 英文单词尽量整词换行
            if current and char.isascii() and char.isalnum():
                head = current.rstrip()
                cut = head.rfind(" ")
                if cut > 0 and len(head) - cut <= 12:
                    lines.append(head[:cut])
                    current = head[cut + 1 :] + char
                    continue
            lines.append(current)
            current = char
        if current:
            lines.append(current)
        return lines

    # ---------- 背景 ----------

    @staticmethod
    def _background(width: int, height: int, top: tuple, bottom: tuple) -> Image.Image:
        strip = bytearray(height * 3)
        for y in range(height):
            ratio = y / max(height - 1, 1)
            index = y * 3
            for channel in range(3):
                strip[index + channel] = int(
                    top[channel] + (bottom[channel] - top[channel]) * ratio
                )
        return Image.frombytes("RGB", (1, height), bytes(strip)).resize(
            (width, height), Image.Resampling.BILINEAR
        )

    def _blur_background(
        self, width: int, height: int, cover: Image.Image
    ) -> Image.Image:
        """把封面裁成卡片比例、模糊并蒙一层浅色，作为背景。

        先缩小到 1/8 尺寸并在四周多留一圈再模糊，裁掉边缘后放大，
        既能抹平边界暗边，又避免对大图做高斯模糊的高开销。
        """
        theme = self.theme
        scale = 8
        sw = max(24, round(width / scale))
        sh = max(24, round(height / scale))
        pad = max(4, round(min(sw, sh) * 0.12))
        fitted = ImageOps.fit(
            cover.convert("RGB"),
            (sw + pad * 2, sh + pad * 2),
            method=Image.Resampling.BILINEAR,
            centering=(0.5, 0.5),
        )
        radius = max(4.0, min(sw, sh) * 0.12)
        blurred = fitted.filter(ImageFilter.GaussianBlur(radius=radius))
        blurred = blurred.crop((pad, pad, pad + sw, pad + sh)).resize(
            (width, height), Image.Resampling.BICUBIC
        )
        scrim = Image.new("RGB", (width, height), (250, 251, 253))
        return Image.blend(blurred, scrim, theme.blur_scrim)

    def _paste_cover(
        self, canvas: Image.Image, cover: Image.Image, box: tuple[int, int]
    ) -> None:
        theme = self.theme
        size = theme.cover_size
        thumb = cover.convert("RGB")
        side = min(thumb.size)
        left = (thumb.width - side) // 2
        upper = (thumb.height - side) // 2
        thumb = thumb.crop((left, upper, left + side, upper + side)).resize(
            (size, size), Image.Resampling.LANCZOS
        )
        mask = Image.new("L", (size, size), 0)
        ImageDraw.Draw(mask).rounded_rectangle(
            (0, 0, size - 1, size - 1), radius=theme.cover_radius, fill=255
        )
        canvas.paste(thumb, box, mask)

    # ---------- 渲染 ----------

    def render(
        self, content: LyricsContent, background: str | None = None
    ) -> bytes:
        theme = self.theme
        mode = normalize_background_mode(
            background if background is not None else theme.background
        )
        credits, body = content.credits, content.body
        if not credits and not body:
            raise ValueError("歌词内容为空")

        omitted = max(0, len(body) - _MAX_LINES)
        if omitted:
            body = body[:_MAX_LINES]

        pad = theme.padding
        has_cover = content.cover is not None
        gutter = theme.cover_size + 28 if has_cover else 0
        text_left = pad + gutter
        text_limit = theme.width - text_left - pad
        body_limit = theme.width - pad * 2

        body_font = self._font(theme.body_size)
        rows: list[tuple[str, int, bool]] = []
        for line in body:
            if not line:
                rows.append(("", 0, True))
                continue
            for piece in self._wrap(line, body_limit, body_font):
                rows.append((piece, int(body_font.getlength(piece)), False))

        title_font = self._font(theme.title_size)
        title = content.title or "未知歌曲"
        title_rows = self._wrap(title, max(text_limit, 120), title_font)[:2]

        header_top = pad
        text_block = (
            26
            + len(title_rows) * (theme.title_size + 8)
            + theme.artist_size
            + theme.meta_size
            + 24
        )
        header_height = max(theme.cover_size, text_block) if has_cover else text_block
        rules_top = header_top + header_height + 26

        # 署名只保留前几条，长名单会把正文挤下去
        credit_font = self._font(theme.credit_size)
        credit_rows: list[str] = []
        for line in credits[:3]:
            credit_rows.extend(self._wrap(line, body_limit, credit_font))
        credits_height = (
            len(credit_rows) * (theme.credit_size + 10) + 22 if credit_rows else 0
        )

        body_height = sum(
            (theme.blank_gap if blank else theme.body_size + theme.line_gap)
            for _, _, blank in rows
        )
        if omitted:
            body_height += theme.credit_size + 24

        # 热评：正文下方加一条分隔线，再放「热评」小字标题与评论文本
        comment_font = self._font(theme.credit_size)
        comment_rows = (
            self._wrap(content.comment, body_limit, comment_font)
            if content.comment
            else []
        )
        comment_height = 0
        if comment_rows:
            comment_height = (
                22  # 分隔线上方留白
                + theme.credit_size
                + 10  # 「热评」标签一行
                + len(comment_rows) * (theme.credit_size + 6)
                + 6
            )
        height = int(
            rules_top + 30 + credits_height + body_height + comment_height + pad
        )

        tint, accent, bottom = self._palette(content.cover)
        if mode == "blur" and content.cover is not None:
            canvas = self._blur_background(theme.width, height, content.cover)
        else:
            canvas = self._background(theme.width, height, tint, bottom)
        img = canvas.convert("RGBA")
        draw = ImageDraw.Draw(img)

        # 标题上方一条短强调条，颜色取自封面
        draw.rounded_rectangle(
            (text_left, header_top, text_left + 46, header_top + 5),
            radius=3,
            fill=accent,
        )

        if content.cover is not None:
            self._paste_cover(img, content.cover, (pad, header_top))

        # 标题区
        y = header_top + 26
        for line in title_rows:
            draw.text(
                (text_left, y),
                line,
                font=title_font,
                fill=theme.text,
            )
            y += theme.title_size + 8
        y += 6

        sub_font = self._font(theme.artist_size)
        draw.text((text_left, y), content.artist or "未知歌手", font=sub_font, fill=theme.sub_text)
        y += theme.artist_size + 8

        meta = " · ".join(part for part in (content.platform, content.duration) if part)
        if meta:
            meta_font = self._font(theme.meta_size)
            # anchor="lm" 与右侧音质徽章共用中轴线
            draw.text(
                (text_left, y + meta_font.size / 2),
                meta,
                font=meta_font,
                fill=theme.meta_text,
                anchor="lm",
            )
            # 音质徽章画在 meta 行（时长）右侧，样式与列表卡同款；
            # 浅色背景上用封面强调色（深色变体），保证对比度
            quality_label = QUALITY_CHIP_LABELS.get(str(content.quality or ""))
            if quality_label:
                meta_w = int(meta_font.getlength(meta))
                _, chip_h = quality_chip_size(quality_label, meta_font)
                chip_y = int(y + meta_font.size / 2 - chip_h / 2)
                draw_quality_chip(
                    img,
                    quality_label,
                    (text_left + meta_w + 10, chip_y),
                    meta_font,
                    accent=accent,
                )

        draw.rectangle((pad, rules_top, theme.width - pad, rules_top), fill=theme.divider)

        # 署名行
        y = rules_top + 28
        for line in credit_rows:
            draw.text((pad, y), line, font=credit_font, fill=theme.credit_text)
            y += theme.credit_size + 10
        if credit_rows:
            y += 22

        # 正文
        for text, _, blank in rows:
            if blank:
                y += theme.blank_gap
                continue
            draw.text((pad, y), text, font=body_font, fill=theme.text)
            y += theme.body_size + theme.line_gap

        if omitted:
            draw.text(
                (pad, y + 2),
                f"（后 {omitted} 行已省略）",
                font=credit_font,
                fill=theme.credit_text,
            )
            y += theme.credit_size + 24

        # 热评区：分隔线 + 「热评」标签 + 评论文本
        if comment_rows:
            y += 22
            draw.rectangle(
                (pad, y, theme.width - pad, y), fill=theme.divider
            )
            y += 20
            draw.text((pad, y), "热评", font=comment_font, fill=theme.sub_text)
            y += theme.credit_size + 10
            for line in comment_rows:
                draw.text((pad, y), line, font=comment_font, fill=theme.credit_text)
                y += theme.credit_size + 6

        buffer = io.BytesIO()
        img.convert("RGB").save(buffer, format="JPEG", quality=_JPEG_QUALITY, optimize=True)
        return buffer.getvalue()

    def draw_lyrics(
        self,
        lyrics: str,
        title: str = "",
        artist: str = "",
        platform: str = "",
        duration: str = "",
        cover: Image.Image | None = None,
        comment: str = "",
        quality: str = "",
        background: str | None = None,
    ) -> bytes:
        """兼容旧调用方式的入口。"""
        credits, body = self.parse_lyrics(lyrics)
        return self.render(
            LyricsContent(
                lyrics=lyrics,
                title=title,
                artist=artist,
                platform=platform,
                duration=duration,
                cover=cover,
                credits=credits,
                body=body,
                comment=comment,
                quality=quality,
            ),
            background=background,
        )
