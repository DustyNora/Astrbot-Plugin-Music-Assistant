from enum import IntEnum
from typing import TYPE_CHECKING

import colorsys

if TYPE_CHECKING:
    from .model import Song


class SendMode(IntEnum):
    """Song send modes."""

    NATIVE_CARD = 1
    ARK_CARD = 2
    RECORD_LINK = 3
    RECORD_LOCAL = 4
    FILE_LINK = 5
    FILE_LOCAL = 6
    TEXT = 7


# Mode alias map.
MODE_MAP_CN: dict[str, SendMode] = {
    "原生卡片": SendMode.NATIVE_CARD,
    "卡片": SendMode.NATIVE_CARD,
    "native_card": SendMode.NATIVE_CARD,
    "card": SendMode.NATIVE_CARD,
    "签名卡片": SendMode.ARK_CARD,
    "ark_card": SendMode.ARK_CARD,
    "ark": SendMode.ARK_CARD,
    "语音链接": SendMode.RECORD_LINK,
    "record_link": SendMode.RECORD_LINK,
    "语音": SendMode.RECORD_LOCAL,
    "本地语音": SendMode.RECORD_LOCAL,
    "record": SendMode.RECORD_LOCAL,
    "record_local": SendMode.RECORD_LOCAL,
    "文件链接": SendMode.FILE_LINK,
    "file_link": SendMode.FILE_LINK,
    "文件": SendMode.FILE_LOCAL,
    "本地文件": SendMode.FILE_LOCAL,
    "file": SendMode.FILE_LOCAL,
    "file_local": SendMode.FILE_LOCAL,
    "文本": SendMode.TEXT,
    "text": SendMode.TEXT,
}


def parse_user_input(arg: str) -> tuple[int, list[str] | None, str | None]:
    """Parse the selected song input format.

    Args:
        arg: Raw user input after the song name.

    Returns:
        A tuple containing the selected index, the chosen send modes, and an
        optional parsing error message.
    """
    parts = arg.split()
    index = 0
    way = None
    modes = None
    mode_map = {
        SendMode.NATIVE_CARD: ["native_card"],
        SendMode.ARK_CARD: ["ark_card"],
        SendMode.RECORD_LINK: ["record_link"],
        SendMode.RECORD_LOCAL: ["record_local"],
        SendMode.FILE_LINK: ["file_link"],
        SendMode.FILE_LOCAL: ["file_local"],
        SendMode.TEXT: ["text"],
    }

    # 情况1: 单个数字 "2"
    if len(parts) == 1 and parts[0].isdigit():
        index = int(parts[0])

    # 情况2: "数字 模式" 格式 "1 2"（数字 数字）
    elif len(parts) == 2 and parts[0].isdigit():
        index = int(parts[0])
        second_part = parts[1]

        # 尝试解析为数字
        if second_part.isdigit():
            mode_value = int(second_part)
            if 1 <= mode_value <= 7:
                way = SendMode(mode_value)
            else:
                return (
                    0,
                    None,
                    "模式数字应为 1-7：1原生卡片 2签名卡片 3语音链接 4本地语音 5文件链接 6本地文件 7文本",
                )
        else:
            # 尝试匹配文本模式
            way = MODE_MAP_CN.get(second_part)
            if way is None:
                return (
                    0,
                    None,
                    "未知模式「"
                    f"{second_part}」，可用模式：原生卡片/签名卡片/语音/语音链接/本地语音/文件/文件链接/本地文件/文本 "
                    "或 1/2/3/4/5/6/7",
                )
    modes = mode_map.get(way) if way else None
    return index, modes, None


LX_PLATFORM_LABELS: dict[str, str] = {
    "wy": "网易云",
    "tx": "QQ音乐",
    "kg": "酷狗",
    "kw": "酷我",
    "qs": "汽水",
    "mg": "咪咕",
}


# 卡片音质徽章用的短标签（列表卡与歌词卡共用），写法对齐主流音乐 App
QUALITY_CHIP_LABELS: dict[str, str] = {
    "standard": "128K",
    "higher": "192K",
    "exhigh": "320K",
    "lossless": "FLAC",
    "flac": "FLAC",
    "hires": "Hi-Res",
    "flac24bit": "24Bit",
    "master": "Master",
    "jymaster": "超清母带",
    "surround": "Atmos",
    "atmos": "Atmos",
    "atmos_plus": "Atmos+",
    "sky": "Sky",
    "jyeffect": "臻音",
    "viper_tape": "蝰蛇母带",
    "dolby": "Dolby",
    "vivid": "Vivid",
    "dts": "DTS:X",
    "aicode": "AICodec",
}


def vivid_accent(rgb: tuple[int, int, int], *, dark_bg: bool = False) -> tuple[int, int, int]:
    """把封面取到的主色整理成适合做小元素强调色的版本。

    同一色相下压住饱和度/明度区间：浅底用深色变体，暗底（如封面照片上）
    用亮色变体，保证描边和文字都清晰不发灰；黑白封面走中性色不硬上色调。
    """
    red, green, blue = (channel / 255 for channel in rgb)
    hue, sat, _val = colorsys.rgb_to_hsv(red, green, blue)
    if sat < 0.06:
        return (232, 235, 241) if dark_bg else (86, 95, 112)
    out = colorsys.hsv_to_rgb(
        hue,
        min(max(sat, 0.40), 0.62),
        0.90 if dark_bg else 0.52,
    )
    return tuple(int(channel * 255) for channel in out)  # type: ignore[return-value]


def quality_chip_size(text: str, font) -> tuple[int, int]:
    """计算音质徽章的 (宽, 高)，与 :func:`draw_quality_chip` 布局一致。"""
    return int(font.getlength(text)) + 16, font.size + 10


def draw_quality_chip(
    canvas,
    text: str,
    position: tuple[int, int],
    font,
    *,
    accent: tuple[int, int, int, int] | None = None,
) -> tuple[int, int]:
    """画一枚描边胶囊音质徽章（纯文字，无图标），返回 (宽, 高)。

    全部颜色都从同一个 accent 派生（描边半透、底更淡、文字最实），
    歌曲卡与歌词卡共用同一套设计语言；accent 缺省时用白色（叠在照片上）。
    """
    from PIL import Image, ImageDraw

    rgb = (accent[0], accent[1], accent[2]) if accent else (255, 255, 255)
    fill = rgb + (26,)
    stroke = rgb + (170,)
    text_fill = rgb + (255,)

    width, height = quality_chip_size(text, font)
    chip = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    d = ImageDraw.Draw(chip)
    d.rounded_rectangle(
        (0, 0, width - 1, height - 1),
        radius=(height - 1) // 2,
        fill=fill,
        outline=stroke,
        width=1,
    )
    d.text(
        (width / 2, height / 2),
        text,
        font=font,
        fill=text_fill,
        anchor="mm",
    )
    canvas.alpha_composite(chip, position)
    return width, height


def song_platform_label(song: "Song") -> str:
    """Return the short platform label stored on a song, when available."""
    params = song.source_params or {}
    code = str(params.get("platform") or "").strip().lower()
    if not code:
        code = (song.source or "").strip().lower()
    return LX_PLATFORM_LABELS.get(code, code.upper() if code else "")



def dominant_color(image) -> tuple[int, int, int]:
    """取一张封面最有代表性的主色。

    平均色（1×1 缩放）通常是脏兮兮的灰棕色；这里先量化出主要色块，
    再在面积前三的色块里挑饱和度最高的一簇，更接近封面的视觉印象。
    """
    import colorsys

    from PIL import Image

    if image.mode == "RGB":
        small = image.resize((48, 48), Image.Resampling.BOX)
    else:
        small = image.convert("RGB").resize((48, 48), Image.Resampling.BOX)
    try:
        quantized = small.quantize(colors=8, method=Image.Quantize.MEDIANCUT)
    except (ValueError, OSError):
        quantized = small.quantize(colors=8)
    palette = quantized.getpalette() or []
    counts = quantized.getcolors(48 * 48) or []
    if not counts or not palette:
        pixel = small.resize((1, 1), Image.Resampling.BOX).getpixel((0, 0))
        return pixel[0], pixel[1], pixel[2]

    def vibrancy(entry: tuple[int, int]) -> float:
        index = entry[1]
        red, green, blue = palette[index * 3 : index * 3 + 3]
        _hue, sat, val = colorsys.rgb_to_hsv(red / 255, green / 255, blue / 255)
        # 偏爱鲜艳且明度居中的色块；过暗或过白的色块降权
        return sat * (0.35 + 0.65 * val)

    top = sorted(counts, reverse=True)[:3]
    best = max(top, key=vibrancy)
    red, green, blue = palette[best[1] * 3 : best[1] * 3 + 3]
    return red, green, blue


def fast_resize(image, size: tuple[int, int]):
    """按目标尺寸选择开销更低的缩放路径。

    整数倍缩小先用 ``reduce``（C 端块平均，600→300 比 Lanczos 快一个量级），
    剩下不足整数倍的比例再用滤波补齐；非整数倍缩小用 HAMMING，放大用
    BILINEAR。输出尺寸不足目标时直接放大，不做额外裁剪。
    """
    if image.size == size:
        return image

    from PIL import Image

    target_w, target_h = size
    factor = min(image.width // target_w, image.height // target_h)
    if factor >= 2:
        reduced = image.reduce(factor)
        if reduced.size == size:
            return reduced
        return reduced.resize(size, Image.Resampling.BILINEAR)
    downscale = target_w <= image.width and target_h <= image.height
    resample = Image.Resampling.HAMMING if downscale else Image.Resampling.BILINEAR
    return image.resize(size, resample)


def tint_from(
    red: int, green: int, blue: int, sat_cap: float, value: float = 0.97
) -> tuple[int, int, int]:
    """把主色转成柔和的背景色：保留色相，限制饱和度并大幅提亮。"""
    import colorsys

    hue, sat, _val = colorsys.rgb_to_hsv(red / 255, green / 255, blue / 255)
    if sat < 0.06:  # 黑白封面不硬上色调，退回中性冷色
        hue = 0.62
        sat = 0.05
    sat = min(sat, sat_cap)
    rgb = colorsys.hsv_to_rgb(hue, sat, value)
    return tuple(int(channel * 255) for channel in rgb)
