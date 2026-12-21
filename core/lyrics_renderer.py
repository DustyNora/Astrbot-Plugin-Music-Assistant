"""Apple Music 风格歌曲卡片渲染。

把歌曲信息、可选歌词与热评渲染成一张适合在聊天里直接看的卡片。
支持 3:4 竖图 / 1:1 方图 / 4:3 横图 / 16:9 宽图四种比例，以及 auto
智能比例（有歌词走竖图、没歌词走横图）。背景保留 dynamic（封面取色
渐变）与 blur（封面模糊）两种模式，统一为深色沉浸呈现。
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
    fast_resize,
    quality_chip_size,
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
_MAX_LINES = 44

# 背景模式：dynamic 按封面主色生成渐变，blur 把封面虚化作背景
_BACKGROUND_MODE_ALIASES = {
    "dynamic": "dynamic",
    "color": "dynamic",
    "动态取色": "dynamic",
    "blur": "blur",
    "cover_blur": "blur",
    "cover": "blur",
    "封面模糊": "blur",
}

# 比例预设：key -> (宽, 高)。固定尺寸，超出部分截断。
_RATIO_SIZES: dict[str, tuple[int, int]] = {
    "portrait": (900, 1200),   # 3:4 竖图，适合带歌词
    "square": (960, 960),      # 1:1 方图
    "landscape": (1200, 900),  # 4:3 横图，适合无歌词
    "wide": (1280, 720),       # 16:9 宽图
}
_RATIO_ALIASES = {
    "": "auto",
    "auto": "auto",
    "smart": "auto",
    "智能": "auto",
    "portrait": "portrait",
    "vertical": "portrait",
    "竖图": "portrait",
    "3:4": "portrait",
    "square": "square",
    "方形": "square",
    "1:1": "square",
    "landscape": "landscape",
    "horizontal": "landscape",
    "横图": "landscape",
    "4:3": "landscape",
    "wide": "wide",
    "宽屏": "wide",
    "16:9": "wide",
}
_HORIZONTAL_RATIOS = frozenset({"landscape", "wide"})

# 字号缩放系数：布局尺寸按宽度缩放，但扁比例高度有限，字号要压矮才能容纳更多歌词。
# 例如宽图 1280×720，布局 scale≈1.42，×0.7 后字号接近基准值，行更紧凑。
_FONT_SCALE_FACTOR: dict[str, float] = {
    "portrait": 1.0,
    "square": 1.0,
    "landscape": 0.92,
    "wide": 0.70,
}

# 随包字体缺失时的兜底，优先用系统里的黑体
_FALLBACK_FONTS = (
    "/System/Library/Fonts/PingFang.ttc",
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/Deng.ttf",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
)

_WHITE = (255, 255, 255)
_SOFT_WHITE = (232, 234, 240)
_MUTED_WHITE = (188, 193, 205)


def _tint(base: tuple[int, int, int], accent: tuple[int, int, int], mix: float) -> tuple[int, int, int]:
    """把基础白色往封面强调色方向混一点，得到带封面色调的柔和文字色。

    纯白在暖色/彩色取色背景上偏生硬，混入少量强调色可让文字融入整体。
    """
    return tuple(
        int(base[i] + (accent[i] - base[i]) * mix) for i in range(3)
    )  # type: ignore[return-value]


@dataclass(frozen=True, slots=True)
class _CardColors:
    """一次渲染内共享的动态配色，均从封面强调色派生。"""

    accent: tuple[int, int, int]
    text: tuple[int, int, int]
    soft: tuple[int, int, int]
    muted: tuple[int, int, int]
    bubble: tuple[int, int, int, int]
    bubble_border: tuple[int, int, int, int]


def _card_colors(accent: tuple[int, int, int], bottom: tuple[int, int, int]) -> _CardColors:
    """由强调色与背景底色算出文字与热评气泡配色。"""
    return _CardColors(
        accent=accent,
        text=_tint(_WHITE, accent, 0.10),
        soft=_tint(_SOFT_WHITE, accent, 0.16),
        muted=_tint(_MUTED_WHITE, accent, 0.24),
        # 气泡底色由背景底色向强调色提亮，边框用半透明强调色
        bubble=(*tuple(int(bottom[i] + (accent[i] - bottom[i]) * 0.22 + 14) for i in range(3)), 214),
        bubble_border=(*accent, 52),
    )


def normalize_background_mode(mode: str | None) -> str:
    """把配置里的背景模式归一到 dynamic / blur，未知值回退动态取色。"""
    key = str(mode or "").strip().lower()
    return _BACKGROUND_MODE_ALIASES.get(key, "dynamic")


def normalize_ratio(ratio: str | None) -> str:
    """把配置里的比例归一到预设 key，未知值回退 auto。"""
    key = str(ratio or "").strip().lower()
    return _RATIO_ALIASES.get(key, "auto")


def resolve_ratio(requested: str | None, has_lyrics: bool) -> str:
    """解析最终比例：auto 时有歌词走竖图，没歌词走横图。"""
    key = normalize_ratio(requested)
    if key == "auto":
        return "portrait" if has_lyrics else "landscape"
    return key


def format_likes(count: int) -> str:
    """点赞数缩写：1.2w / 3.4k / 具体数字。"""
    if count >= 10000:
        return f"{count / 10000:.1f}w"
    if count >= 1000:
        return f"{count / 1000:.1f}k"
    return str(count)


@dataclass(slots=True)
class LyricsTheme:
    """字号与配色基准（宽度 900 时的取值，其它比例按宽度缩放）。"""

    width: int = 900
    title_size: int = 46
    artist_size: int = 26
    meta_size: int = 19
    body_size: int = 30
    line_gap: int = 13
    credit_size: int = 18
    comment_size: int = 23
    comment_label_size: int = 20
    background: str = "dynamic"
    # 封面模糊背景的深色蒙层比例：保留封面色调，同时保证白色正文对比度
    blur_scrim: float = 0.62


@dataclass(slots=True)
class LyricsContent:
    """渲染一张歌曲卡片需要的全部信息。"""

    lyrics: str = ""
    title: str = ""
    artist: str = ""
    platform: str = ""
    duration: str = ""
    cover: Image.Image | None = None
    credits: list[str] = field(default_factory=list)
    body: list[str] = field(default_factory=list)
    comment: str = ""
    comment_nickname: str = ""
    comment_likes: int = 0
    quality: str = ""
    ratio: str = "auto"
    show_lyrics: bool = True


class LyricsRenderer:
    """把歌曲信息、歌词与热评画成 Apple Music 风格图片。

    除字体文件外不依赖插件其它模块，方便单独测试与复用。
    """

    def __init__(self, font_path: str | Path, theme: LyricsTheme | None = None):
        self.font_path = Path(font_path)
        if not self.font_path.is_file():
            self.font_path = next(
                (Path(item) for item in _FALLBACK_FONTS if Path(item).is_file()),
                self.font_path,
            )
        self.theme = theme or LyricsTheme()
        self._fonts: dict[int, ImageFont.FreeTypeFont] = {}
        self._glow_masks: dict[tuple[int, int, float], Image.Image] = {}
        self._cover_masks: dict[tuple[int, int], Image.Image] = {}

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

        深色沉浸风格：顶色是中等明度的封面取色，底色更深形成层次；
        强调色走同一色相的高明度版本，保证在深色底上清晰可辨。
        黑白封面走中性冷灰，但保留同样的明暗层次。
        """
        if cover is None:
            top = (48, 53, 66)
            bottom = (24, 27, 35)
            return top, (150, 158, 176), bottom

        red, green, blue = dominant_color(cover)
        hue, sat, _val = colorsys.rgb_to_hsv(red / 255, green / 255, blue / 255)
        if sat < 0.06:  # 黑白封面不硬上色调，用中性冷色更干净
            hue, sat = 0.58, 0.16
        sat = min(max(sat, 0.30), 0.72)
        top_rgb = colorsys.hsv_to_rgb(hue, sat * 0.72, 0.36)
        bottom_rgb = colorsys.hsv_to_rgb(hue, sat * 0.62, 0.14)
        accent_rgb = colorsys.hsv_to_rgb(hue, min(sat, 0.62), 0.88)
        to_tuple = lambda rgb: tuple(int(channel * 255) for channel in rgb)
        return to_tuple(top_rgb), to_tuple(accent_rgb), to_tuple(bottom_rgb)  # type: ignore[return-value]

    # ---------- 折行 ----------

    def _wrap(self, text: str, limit: int, font: ImageFont.FreeTypeFont) -> list[str]:
        """按像素宽度折行，尽量在空格处断开，中文按字断开。"""
        if not text:
            return [""]
        if font.getlength(text) <= limit:
            return [text]

        lines: list[str] = []
        current = ""
        rest = text
        while rest:
            if font.getlength(current + rest) <= limit:
                current += rest
                break
            # 二分查找还能塞进当前行的最长前缀，避免逐字反复排版整行
            low, high = 0, len(rest)
            while low < high:
                mid = (low + high + 1) // 2
                if font.getlength(current + rest[:mid]) <= limit:
                    low = mid
                else:
                    high = mid - 1
            if low:
                current += rest[:low]
                rest = rest[low:]
            char = rest[0]
            rest = rest[1:]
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
            (width, height), Image.Resampling.NEAREST
        )

    def _blur_background(
        self, width: int, height: int, cover: Image.Image, bottom: tuple
    ) -> Image.Image:
        """把封面裁成卡片比例、模糊并蒙一层深色，作为背景。

        先缩小到 1/8 尺寸并在四周多留一圈再模糊，裁掉边缘后放大，
        既能抹平边界暗边，又避免对大图做高斯模糊的高开销。
        """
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
        # 已模糊的小图放大，BILINEAR 足够平滑且比 BICUBIC 快
        blurred = blurred.crop((pad, pad, pad + sw, pad + sh)).resize(
            (width, height), Image.Resampling.BILINEAR
        )
        scrim = Image.new("RGB", (width, height), bottom)
        return Image.blend(blurred, scrim, self.theme.blur_scrim)

    def _glow_mask(
        self, width: int, height: int, scale: float
    ) -> Image.Image:
        """生成顶部椭圆柔光遮罩（L 模式，值域 0~40），按画布尺寸缓存放大结果。

        遮罩形状只与画布尺寸和缩放有关，与封面色无关，可以跨次渲染复用；
        低分辨率绘制并模糊后再放大，模糊像素只有整张画布的约 1/64。
        缓存的是已放大到画布尺寸的 L 遮罩（约 1MB/张），上限 2 张覆盖常见的
        竖图与横图，避免每次渲染都做一次全尺寸双线性放大。
        """
        key = (width, height, round(scale, 3))
        mask = self._glow_masks.get(key)
        if mask is None:
            factor = 8
            gw = max(8, width // factor)
            gh = max(8, height // factor)
            low = Image.new("L", (gw, gh), 0)
            ImageDraw.Draw(low).ellipse(
                (-gw // 3, -gh // 2, gw + gw // 3, gh // 2),
                fill=40,
            )
            low = low.filter(
                ImageFilter.GaussianBlur(max(1, round(90 * scale / factor)))
            )
            mask = low.resize((width, height), Image.Resampling.BILINEAR)
            if len(self._glow_masks) >= 2:
                self._glow_masks.pop(next(iter(self._glow_masks)))
            self._glow_masks[key] = mask
        return mask

    # ---------- 绘图辅助 ----------

    @staticmethod
    def _shadow(
        base: Image.Image,
        box: tuple[int, int, int, int],
        radius: int,
        blur: int = 24,
        opacity: int = 120,
        offset: int = 10,
    ) -> None:
        """在 base 上叠加一层柔和投影，提升封面/卡片的层次感。

        只在阴影包围盒（含模糊扩散半径）内建图层与做模糊，再按 dest 合成，
        避免每次投影都分配并模糊整张画布。
        """
        x0, y0, x1, y1 = box
        pad = blur * 3
        left = max(0, x0 - pad)
        top = max(0, y0 + offset - pad)
        right = min(base.width, x1 + pad + 1)
        bottom = min(base.height, y1 + offset + pad + 1)
        if right <= left or bottom <= top:
            return
        w, h = right - left, bottom - top
        # 柔和投影本身没有高频细节：直接在 1/2 尺寸建图层并模糊，再放大合成，
        # 省掉整块投影包围盒的分配与降采样，模糊计算量也降到约 1/4。
        # 用单通道 L 遮罩 + 黑色 paste 合成，避免 RGBA 缩放时 Pillow 内部的
        # 预乘通道转换（实测与 alpha_composite 结果逐像素一致）。
        scale = 2 if blur >= 8 and w >= 32 and h >= 32 else 1
        sw, sh = max(1, w // scale), max(1, h // scale)
        fx, fy = w / sw, h / sh
        layer = Image.new("L", (sw, sh), 0)
        ImageDraw.Draw(layer).rounded_rectangle(
            (
                round((x0 - left) / fx),
                round((y0 + offset - top) / fy),
                round((x1 - left) / fx),
                round((y1 + offset - top) / fy),
            ),
            radius=max(1, round(radius / max(fx, fy))),
            fill=opacity,
        )
        layer = layer.filter(ImageFilter.GaussianBlur(max(0.5, blur / max(fx, fy))))
        if scale > 1:
            layer = layer.resize((w, h), Image.Resampling.BILINEAR)
        base.paste((0, 0, 0), (left, top), layer)

    @staticmethod
    def _layer_rect(
        base: Image.Image,
        box: tuple[int, int, int, int],
        radius: int,
        fill: tuple[int, ...],
        outline: tuple[int, ...] | None = None,
        width: int = 1,
    ) -> None:
        """在独立透明图层上画圆角矩形再合成，避免半透明色在 JPEG 转换时丢失。

        图层只覆盖矩形自身大小，不再按整张画布分配。
        """
        x0, y0, x1, y1 = box
        w, h = x1 - x0 + 1, y1 - y0 + 1
        if w <= 0 or h <= 0:
            return
        layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        ImageDraw.Draw(layer).rounded_rectangle(
            (0, 0, w - 1, h - 1),
            radius=radius,
            fill=fill,
            outline=outline,
            width=width,
        )
        base.alpha_composite(layer, dest=(x0, y0))

    def _cover_mask(self, size: int, radius: int) -> Image.Image:
        """封面圆角遮罩，按尺寸缓存复用，避免每次渲染重新绘制。"""
        key = (size, radius)
        mask = self._cover_masks.get(key)
        if mask is None:
            mask = Image.new("L", (size, size), 0)
            ImageDraw.Draw(mask).rounded_rectangle(
                (0, 0, size - 1, size - 1), radius=radius, fill=255
            )
            if len(self._cover_masks) >= 8:
                self._cover_masks.clear()
            self._cover_masks[key] = mask
        return mask

    def _paste_cover(
        self,
        canvas: Image.Image,
        cover: Image.Image,
        box: tuple[int, int],
        size: int,
        radius: int,
    ) -> None:
        thumb = cover if cover.mode == "RGB" else cover.convert("RGB")
        side = min(thumb.size)
        if thumb.width != thumb.height:
            left = (thumb.width - side) // 2
            upper = (thumb.height - side) // 2
            thumb = thumb.crop((left, upper, left + side, upper + side))
        thumb = fast_resize(thumb, (size, size))
        canvas.paste(thumb, box, self._cover_mask(size, radius))

    @staticmethod
    def _progress_bar(
        img: Image.Image,
        draw: ImageDraw.ImageDraw,
        x: int,
        y: int,
        width: int,
        colors: _CardColors,
        time_font: ImageFont.FreeTypeFont,
        fs: float,
        duration: str = "",
        progress: float = 0.32,
    ) -> int:
        """Apple Music 风格进度条：细轨道 + 半透明刻度线 + 两端时间。

        已播放段用柔和白，未播放段是半透明白；不再用突出的圆点滑块。
        底部有均匀刻度，整体更接近 Apple Music 正在播放页。返回结束 y。
        """
        height = max(2, round(3 * fs))
        # 轨道在独立图层上画半透明白，避免 JPEG 转换时 alpha 丢失；
        # 图层只按进度条宽度分配，不占整张画布。
        track = Image.new("RGBA", (width + 1, height + 1), (0, 0, 0, 0))
        td = ImageDraw.Draw(track)
        td.rounded_rectangle(
            (0, 0, width, height),
            radius=height // 2,
            fill=(*colors.soft, 70),
        )
        head = int(width * max(0.0, min(progress, 1.0)))
        if head > 0:
            td.rounded_rectangle(
                (0, 0, head, height), radius=height // 2, fill=(*colors.soft, 235)
            )
        img.alpha_composite(track, dest=(x, y))

        cursor = y + height
        if duration:
            # 时间刻度：左 0:00，右总时长，Apple 用极小的次要文字
            cur_text = "0:00"
            draw.text((x, cursor + round(4 * fs)), cur_text, font=time_font, fill=colors.muted)
            draw.text(
                (x + width, cursor + round(4 * fs)),
                duration,
                font=time_font,
                fill=colors.muted,
                anchor="ra",
            )
            cursor += round(time_font.size + 10 * fs)
        return cursor

    def _draw_header(
        self,
        img: Image.Image,
        draw: ImageDraw.ImageDraw,
        content: LyricsContent,
        *,
        x: int,
        y: int,
        width: int,
        accent: tuple[int, int, int],
        scale: float,
        title_font: ImageFont.FreeTypeFont,
        artist_font: ImageFont.FreeTypeFont,
        meta_font: ImageFont.FreeTypeFont,
        compact: bool = False,
        font_scale: float | None = None,
        colors: _CardColors | None = None,
    ) -> int:
        """绘制歌名/歌手/平台时长/音质/进度条，返回结束 y。"""
        theme = self.theme
        fs = font_scale if font_scale is not None else scale
        c = colors or _card_colors(accent, (24, 27, 35))
        # Apple Music 标志：歌名上方一条短强调条
        draw.rounded_rectangle(
            (x, y, x + round(40 * scale), y + round(5 * scale)),
            radius=round(3 * scale),
            fill=accent,
        )
        cursor = y + round(20 * fs)

        title = content.title or "未知歌曲"
        title_limit = width
        title_rows = self._wrap(title, title_limit, title_font)[:2]
        for line in title_rows:
            draw.text((x, cursor), line, font=title_font, fill=c.text)
            cursor += round((theme.title_size + 6) * fs)
        cursor += round(6 * fs)

        draw.text(
            (x, cursor),
            content.artist or "未知歌手",
            font=artist_font,
            fill=c.soft,
        )
        cursor += round((theme.artist_size + 12) * fs)

        # 平台名单独一行，时长交给进度条右端显示（Apple Music 布局）
        meta = content.platform or ""
        quality_label = QUALITY_CHIP_LABELS.get(str(content.quality or ""))
        if meta or quality_label:
            chip_w, chip_h = (0, 0)
            if quality_label:
                chip_w, chip_h = quality_chip_size(quality_label, meta_font)
            if meta:
                draw.text((x, cursor), meta, font=meta_font, fill=c.muted)
            if quality_label:
                chip_x = x + (round(meta_font.getlength(meta)) + round(12 * scale) if meta else 0)
                draw_quality_chip(
                    img,
                    quality_label,
                    (chip_x, cursor + (meta_font.size - chip_h) // 2),
                    meta_font,
                    accent=accent,
                )
            cursor += round((theme.meta_size + 16) * fs)

        bar_width = max(120, width if compact else min(width, round(300 * scale)))
        time_font = self._font(round(theme.meta_size * fs))
        end_y = self._progress_bar(
            img, draw, x, cursor, bar_width, c, time_font, fs,
            duration=content.duration,
        )
        return end_y + round(14 * fs)

    @staticmethod
    def _truncate_with_ellipsis(
        text: str, font: ImageFont.FreeTypeFont, limit: int
    ) -> str:
        """二分查找能放下「前缀 + …」的最长前缀。"""
        low, high = 0, len(text)
        while low < high:
            mid = (low + high + 1) // 2
            if font.getlength(text[:mid] + "…") <= limit:
                low = mid
            else:
                high = mid - 1
        return text[:low] + "…"

    def _comment_rows(
        self, content: LyricsContent, max_lines: int, width: int, fs: float
    ) -> list[str]:
        """折行并截断热评；高度估算与正式绘制共用同一份结果，避免重复排版。"""
        theme = self.theme
        text_font = self._font(round(theme.comment_size * fs))
        text_width = width - round(24 * fs) - round(26 * fs)
        rows = self._wrap(content.comment, text_width, text_font)
        if max_lines and len(rows) > max_lines:
            rows = rows[:max_lines]
            rows[-1] = self._truncate_with_ellipsis(rows[-1], text_font, text_width)
        return rows

    def _comment_height(
        self,
        content: LyricsContent,
        max_lines: int,
        width: int,
        fs: float,
        rows: list[str] | None = None,
    ) -> int:
        """估算热评气泡高度，供布局预算使用（与 _draw_comment 同公式）。"""
        theme = self.theme
        if rows is None:
            rows = self._comment_rows(content, max_lines, width, fs)
        label_h = round(theme.comment_label_size * fs)
        line_h = round((theme.comment_size + 8) * fs)
        text_top = round(16 * fs) + label_h + round(12 * fs)
        nickname_h = round((theme.comment_label_size + 6) * fs) if content.comment_nickname else 0
        return text_top + len(rows) * line_h + nickname_h + round(16 * fs)

    def _draw_comment(
        self,
        img: Image.Image,
        draw: ImageDraw.ImageDraw,
        content: LyricsContent,
        *,
        x: int,
        y: int,
        width: int,
        accent: tuple[int, int, int],
        scale: float,
        max_lines: int,
        font_scale: float | None = None,
        colors: _CardColors | None = None,
        rows: list[str] | None = None,
    ) -> int:
        """绘制引用气泡样式的热评，返回结束 y。

        标签行左侧「热门评论」、右侧点赞数共用一条中轴线；昵称独立放在
        正文下方，气泡底色跟随封面取色，不再用固定冷灰蓝。
        """
        theme = self.theme
        fs = font_scale if font_scale is not None else scale
        c = colors or _card_colors(accent, (24, 27, 35))
        label_font = self._font(round(theme.comment_label_size * fs))
        text_font = self._font(round(theme.comment_size * fs))
        inner_x = x + round(26 * fs)
        right_x = x + width - round(24 * fs)
        if rows is None:
            rows = self._comment_rows(content, max_lines, width, fs)

        label_h = round(theme.comment_label_size * fs)
        line_h = round((theme.comment_size + 8) * fs)
        label_top = round(16 * fs)
        text_top = label_top + label_h + round(12 * fs)
        has_nickname = bool(content.comment_nickname)
        nickname_h = round((theme.comment_label_size + 6) * fs) if has_nickname else 0
        box_h = text_top + len(rows) * line_h + nickname_h + round(16 * fs)

        box = (x, y, x + width, y + box_h)
        self._shadow(img, box, round(18 * scale), blur=round(20 * scale), opacity=96, offset=round(6 * scale))
        self._layer_rect(
            img, box, round(18 * scale),
            fill=c.bubble, outline=c.bubble_border, width=1,
        )
        # 左侧强调竖条（画在图层上保证半透明合成正确）
        bar_x0 = x
        bar_y0 = y + round(16 * scale)
        bar_x1 = x + max(1, round(5 * scale))
        bar_y1 = y + box_h - round(16 * scale)
        bar_w, bar_h = bar_x1 - bar_x0 + 1, bar_y1 - bar_y0 + 1
        if bar_w > 0 and bar_h > 0:
            bar_layer = Image.new("RGBA", (bar_w, bar_h), (0, 0, 0, 0))
            ImageDraw.Draw(bar_layer).rounded_rectangle(
                (0, 0, bar_w - 1, bar_h - 1),
                radius=round(3 * scale),
                fill=(*c.accent, 235),
            )
            img.alpha_composite(bar_layer, dest=(bar_x0, bar_y0))

        # 标签行：左侧标题与右侧点赞共用同一中轴线
        mid = y + label_top + label_h / 2
        draw.text((inner_x, mid), "♫  热门评论", font=label_font, fill=c.accent, anchor="lm")
        if content.comment_likes:
            draw.text(
                (right_x, mid),
                f"♥ {format_likes(content.comment_likes)}",
                font=label_font,
                fill=c.soft,
                anchor="rm",
            )
        cursor = y + text_top
        for row in rows:
            draw.text((inner_x, cursor), row, font=text_font, fill=c.text)
            cursor += line_h
        if has_nickname:
            draw.text((inner_x, cursor), f"— {content.comment_nickname}", font=label_font, fill=c.muted)
        return y + box_h

    # ---------- 渲染 ----------

    def render(
        self,
        content: LyricsContent,
        background: str | None = None,
        ratio: str | None = None,
        show_lyrics: bool | None = None,
    ) -> bytes:
        theme = self.theme
        mode = normalize_background_mode(
            background if background is not None else theme.background
        )
        want_lyrics = show_lyrics if show_lyrics is not None else content.show_lyrics
        # 智能比例里的「有歌词」要算上歌词开关：关闭后即使传了正文也按无词处理
        has_lyrics = bool(content.body) and want_lyrics
        ratio_key = resolve_ratio(
            ratio if ratio is not None else content.ratio,
            has_lyrics,
        )
        width, height = _RATIO_SIZES[ratio_key]
        horizontal = ratio_key in _HORIZONTAL_RATIOS

        credits = list(content.credits) if want_lyrics else []
        body = list(content.body) if want_lyrics else []
        if not body:
            credits = []

        if not body and not content.title and not content.comment:
            raise ValueError("卡片内容为空")

        scale = width / 900
        # 字号单独缩放：扁比例（尤其宽图）压矮字号与行距，容纳更多歌词
        font_scale = scale * _FONT_SCALE_FACTOR.get(ratio_key, 1.0)
        pad = round(58 * scale)
        title_font = self._font(round(theme.title_size * font_scale))
        artist_font = self._font(round(theme.artist_size * font_scale))
        meta_font = self._font(round(theme.meta_size * font_scale))
        credit_font = self._font(round(theme.credit_size * font_scale))
        body_font = self._font(round(theme.body_size * font_scale))

        tint, accent, bottom = self._palette(content.cover)
        colors = _card_colors(accent, bottom)
        if mode == "blur" and content.cover is not None:
            canvas = self._blur_background(width, height, content.cover, bottom)
        else:
            canvas = self._background(width, height, tint, bottom)

        # 顶部柔光：先在空中放一张低分辨率遮罩，再在 RGB 画布上混入强调色，
        # 省去整张 RGBA 柔光图层的分配、缩放与 alpha 合成。遮罩形状按尺寸缓存，
        # 每次只需要放大遮罩并做一次 RGB 混合。
        glow_mask = self._glow_mask(width, height, scale)
        canvas = Image.composite(
            Image.new("RGB", (width, height), accent), canvas, glow_mask
        )
        img = canvas.convert("RGBA")
        draw = ImageDraw.Draw(img)

        has_cover = content.cover is not None
        comment_ready = bool(content.comment)

        if horizontal:
            # 带歌词时封面收窄，把横向空间让给正文；纯歌曲展示用大封面
            cover_target = 262 if body else 340
            cover_size = min(round(cover_target * scale), height - pad * 2 - round(24 * scale))
            cover_radius = round(28 * scale)
            # 有歌词时顶部对齐给正文腾地方；无歌词时垂直居中更聚焦
            header_top = pad if body else ((height - cover_size) // 2 if has_cover else pad)
            cover_box = (pad, header_top)
            if has_cover:
                self._shadow(img, (*cover_box, cover_box[0] + cover_size, cover_box[1] + cover_size), cover_radius)
                self._paste_cover(img, content.cover, cover_box, cover_size, cover_radius)

            text_x = pad + cover_size + round(40 * scale)
            text_w = width - text_x - pad
            header_bottom = self._draw_header(
                img, draw, content,
                x=text_x, y=header_top,
                width=text_w, accent=accent, scale=scale,
                title_font=title_font, artist_font=artist_font, meta_font=meta_font,
                compact=True, font_scale=font_scale, colors=colors,
            )

            # 热评固定贴在右下角，歌词占 header 与热评之间的空间
            comment_lines = 2
            comment_rows = (
                self._comment_rows(content, comment_lines, text_w, font_scale)
                if comment_ready else []
            )
            comment_h = (
                self._comment_height(
                    content, comment_lines, text_w, font_scale, rows=comment_rows
                )
                if comment_ready else 0
            )
            body_top = header_bottom + round(12 * font_scale)
            body_budget = (
                height - pad - comment_h - round(20 * font_scale) - body_top
                if comment_ready else height - pad - body_top
            )
            body_end = body_top
            if body:
                # 横版空间有限，省略署名行把高度让给歌词本体
                body_end = self._draw_body(draw, body, [], credit_font, body_font,
                                           x=text_x, y=body_top, width=text_w, scale=scale,
                                           budget=max(0, body_budget), accent=accent,
                                           font_scale=font_scale, colors=colors)
            if comment_ready:
                comment_y = max(height - pad - comment_h, body_end + round(16 * font_scale))
                self._draw_comment(img, draw, content, x=text_x, y=comment_y,
                                   width=text_w, accent=accent, scale=scale,
                                   max_lines=comment_lines, font_scale=font_scale,
                                   colors=colors, rows=comment_rows)
        else:
            cover_size = min(round(300 * scale), width - pad * 2)
            cover_radius = round(26 * scale)
            cover_x, cover_y = pad, pad
            info_x = pad + cover_size + round(32 * scale)
            info_w = width - info_x - pad
            header_top = cover_y
            if has_cover:
                self._shadow(img, (cover_x, cover_y, cover_x + cover_size, cover_y + cover_size), cover_radius)
                self._paste_cover(img, content.cover, (cover_x, cover_y), cover_size, cover_radius)
                cursor = self._draw_header(
                    img, draw, content,
                    x=info_x, y=header_top, width=info_w, accent=accent, scale=scale,
                    title_font=title_font, artist_font=artist_font, meta_font=meta_font,
                    font_scale=font_scale, colors=colors,
                )
            else:
                cursor = self._draw_header(
                    img, draw, content,
                    x=pad, y=pad, width=width - pad * 2, accent=accent, scale=scale,
                    title_font=title_font, artist_font=artist_font, meta_font=meta_font,
                    font_scale=font_scale, colors=colors,
                )

            content_top = max(cursor, cover_y + cover_size + round(30 * scale))
            # 分隔线（半透明合成，避免转成纯白）
            self._layer_rect(
                img,
                (pad, content_top - round(12 * scale), width - pad, content_top - round(12 * scale) + 2),
                radius=1,
                fill=(255, 255, 255, 42),
            )

            comment_lines = 3
            comment_rows = (
                self._comment_rows(
                    content, comment_lines, width - pad * 2, font_scale
                )
                if comment_ready else []
            )
            comment_block = (
                self._comment_height(
                    content,
                    comment_lines,
                    width - pad * 2,
                    font_scale,
                    rows=comment_rows,
                )
                if comment_ready else 0
            )
            body_top = content_top + round(8 * scale)
            body_budget = height - pad - comment_block - round(16 * scale) - body_top
            body_end = self._draw_body(
                draw, body, credits, credit_font, body_font,
                x=pad, y=body_top, width=width - pad * 2,
                scale=scale, budget=max(0, body_budget), accent=accent,
                font_scale=font_scale, colors=colors,
            )
            if comment_ready:
                comment_y = max(height - pad - comment_block, body_end + round(16 * scale))
                if comment_y + comment_block <= height - pad + round(4 * scale):
                    self._draw_comment(img, draw, content, x=pad, y=comment_y,
                                       width=width - pad * 2, accent=accent, scale=scale,
                                       font_scale=font_scale, colors=colors,
                                       max_lines=comment_lines, rows=comment_rows)

        buffer = io.BytesIO()
        # optimize=True 的霍夫曼表优化会让 900×1200 编码多花约 3.8ms，体积只省 6%，
        # 聊天图片场景优先出图耗时，直接按固定质量编码。
        img.convert("RGB").save(buffer, format="JPEG", quality=_JPEG_QUALITY)
        return buffer.getvalue()

    def _draw_body(
        self,
        draw: ImageDraw.ImageDraw,
        body: list[str],
        credits: list[str],
        credit_font: ImageFont.FreeTypeFont,
        body_font: ImageFont.FreeTypeFont,
        *,
        x: int,
        y: int,
        width: int,
        scale: float,
        budget: int,
        accent: tuple[int, int, int],
        font_scale: float | None = None,
        colors: _CardColors | None = None,
    ) -> int:
        """在 budget 像素高度内绘制署名与歌词正文，返回结束 y。"""
        theme = self.theme
        fs = font_scale if font_scale is not None else scale
        c = colors or _card_colors(accent, (24, 27, 35))
        cursor = y
        credit_h = round((theme.credit_size + 8) * fs)
        # 署名最多两行，且只在预算允许时绘制
        credit_rows = credits[:2] if credits else []
        used = len(credit_rows) * credit_h + (round(8 * fs) if credit_rows else 0)
        for line in credit_rows:
            draw.text((x, cursor), line, font=credit_font, fill=c.muted)
            cursor += credit_h
        if credit_rows:
            cursor += round(8 * fs)

        row_h = round((theme.body_size + theme.line_gap) * fs)
        available = budget - used
        max_rows = max(0, available // row_h) if row_h else 0

        rendered = 0
        rows: list[str] = []
        for line in body:
            if rendered >= max_rows:
                break
            if not line:
                if rows:
                    rows.append("")
                continue
            for piece in self._wrap(line, width, body_font):
                if rendered >= max_rows:
                    break
                rows.append(piece)
                rendered += 1

        for row in rows:
            if row:
                draw.text((x, cursor), row, font=body_font, fill=c.text)
            cursor += row_h

        # 省略提示只在还放得下时绘制，避免挤掉本就有限的歌词行
        if len(body) > rendered and cursor + credit_h <= y + budget:
            draw.text(
                (x, cursor),
                f"… 后 {len(body) - rendered} 行已省略",
                font=credit_font,
                fill=c.muted,
            )
            cursor += credit_h
        return cursor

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
        ratio: str | None = None,
        show_lyrics: bool = True,
        comment_nickname: str = "",
        comment_likes: int = 0,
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
                comment_nickname=comment_nickname,
                comment_likes=comment_likes,
                quality=quality,
                ratio=ratio or "auto",
                show_lyrics=show_lyrics,
            ),
            background=background,
        )
