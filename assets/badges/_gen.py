"""生成 README 使用的本地徽章与横幅 SVG（不依赖 shields.io）。

横幅上的两处点缀直接用插件图标（Apple Music 轮廓 + 双音符）的
同一份路径，配色与图标一致，不再另画一套音符。
"""

import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from logo import BODY as ICON_BODY  # noqa: E402
from logo import NOTE as ICON_NOTE  # noqa: E402

FONT = "Verdana,Geneva,DejaVu Sans,sans-serif"
CHAR_W = 6.6  # 11px Verdana 的平均字宽，够用即可

BADGES = {
    "version": ("Version", "0.1.0", "#007ec6"),
    "license": ("License", "AGPL-3.0", "#007ec6"),
    "python": ("Python", "3.10+", "#007ec6"),
    "astrbot": ("AstrBot", "4.29.4+", "#c9703a"),
}


def width(text: str) -> float:
    return round(10 + CHAR_W * len(text), 1)


def badge(label: str, value: str, color: str) -> str:
    lw, vw = width(label), width(value)
    total = round(lw + vw, 1)
    lx, vx = round(lw / 2, 1), round(lw + vw / 2, 1)
    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="{total:g}" height="20" role="img" aria-label="{label}: {value}">
  <title>{label}: {value}</title>
  <linearGradient id="s" x2="0" y2="100%">
    <stop offset="0" stop-color="#bbb" stop-opacity=".1"/>
    <stop offset="1" stop-opacity=".1"/>
  </linearGradient>
  <clipPath id="r"><rect width="{total:g}" height="20" rx="3" fill="#fff"/></clipPath>
  <g clip-path="url(#r)">
    <rect width="{lw:g}" height="20" fill="#4a4f58"/>
    <rect x="{lw:g}" width="{vw:g}" height="20" fill="{color}"/>
    <rect width="{total:g}" height="20" fill="url(#s)"/>
  </g>
  <g fill="#fff" text-anchor="middle" font-family="{FONT}" font-size="11">
    <text x="{lx:g}" y="15" fill="#010101" fill-opacity=".3">{label}</text>
    <text x="{lx:g}" y="14">{label}</text>
    <text x="{vx:g}" y="15" fill="#010101" fill-opacity=".3">{value}</text>
    <text x="{vx:g}" y="14">{value}</text>
  </g>
</svg>
"""


def waveform(count: int = 58, step: float = 10.6, left: float = 44.0) -> str:
    """贴着底边的一条声波纹理，两端渐隐。"""
    baseline = 170.0
    bars = []
    for i in range(count):
        t = i / (count - 1)
        envelope = math.sin(math.pi * t) ** 1.2
        jitter = 0.3 + 0.7 * abs(math.sin(i * 1.9 + 0.8))
        height = round(4 + 17 * envelope * jitter, 1)
        opacity = round(0.03 + 0.10 * envelope, 3)
        x = round(left + i * step, 1)
        bars.append(
            f'  <rect x="{x:g}" y="{baseline - height:g}" width="3" '
            f'height="{height:g}" rx="1.5" fill="#07c160" fill-opacity="{opacity:g}"/>'
        )
    return "\n".join(bars)


def icon_ornament(x: float, y: float, size: float) -> str:
    """把插件图标本身作为左端点缀（squircle 底 + 双音符）。

    Args:
        x: 左上角横坐标。
        y: 左上角纵坐标。
        size: 边长，内部按 361 的 viewBox 等比缩放。
    """
    return f"""  <svg x="{x:g}" y="{y:g}" width="{size:g}" height="{size:g}" viewBox="0 0 361 361">
    <path d="{ICON_BODY}" fill-rule="evenodd" clip-rule="evenodd" fill="url(#tile)"/>
    <path d="{ICON_BODY}" fill="none" stroke="#0f3d29" stroke-opacity=".1" stroke-width="3"/>
    <path d="{ICON_NOTE}" fill-rule="evenodd" clip-rule="evenodd" fill="url(#note)"/>
  </svg>"""


def note_ornament(x: float, y: float, size: float, opacity: float) -> str:
    """右端的双音符点缀，取自同一份图标路径，只保留符号本身。

    Args:
        x: 左上角横坐标。
        y: 左上角纵坐标。
        size: 图形高度。
        opacity: 填充透明度。
    """
    return f"""  <svg x="{x:g}" y="{y:g}" width="{size * 0.79:g}" height="{size:g}" viewBox="69 53 198 249" fill="#07c160" fill-opacity="{opacity:g}">
    <path d="{ICON_NOTE}" fill-rule="evenodd" clip-rule="evenodd"/>
  </svg>"""


def banner() -> str:
    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="720" height="170" viewBox="0 0 720 170" role="img" aria-label="Astrbot Plugin Music Assistant">
  <title>Astrbot Plugin Music Assistant</title>
  <defs>
    <linearGradient id="bg" x1="0" y1="0" x2="0.4" y2="1">
      <stop offset="0%" stop-color="#262b33"/>
      <stop offset="55%" stop-color="#1a1e25"/>
      <stop offset="100%" stop-color="#111318"/>
    </linearGradient>
    <radialGradient id="glow" cx="0.26" cy="0.12" r="0.8">
      <stop offset="0%" stop-color="#07c160" stop-opacity="0.08"/>
      <stop offset="100%" stop-color="#07c160" stop-opacity="0"/>
    </radialGradient>
    <!-- 底比图标本身压暗一档，避免纯白在深色横幅上过亮 -->
    <linearGradient id="tile" x1="30" y1="10" x2="330" y2="351" gradientUnits="userSpaceOnUse">
      <stop offset="0" stop-color="#f4fbf7"/>
      <stop offset="1" stop-color="#d2e9dd"/>
    </linearGradient>
    <linearGradient id="note" x1="180" y1="60" x2="180" y2="300" gradientUnits="userSpaceOnUse">
      <stop offset="0" stop-color="#2ed47f"/>
      <stop offset="1" stop-color="#07c160"/>
    </linearGradient>
  </defs>
  <rect width="720" height="170" rx="16" fill="url(#bg)"/>
  <rect width="720" height="170" rx="16" fill="url(#glow)"/>
{waveform()}
{icon_ornament(38, 56, 58)}
{note_ornament(614, 54, 62, 0.2)}
  <rect x="343" y="38" width="34" height="3" rx="1.5" fill="#07c160" fill-opacity="0.85"/>
  <text x="360" y="86" text-anchor="middle" font-family="Segoe UI,Helvetica Neue,Arial,sans-serif"
        font-size="30" font-weight="600" fill="#f6f4ef" letter-spacing="0.2">Astrbot Plugin Music Assistant</text>
  <text x="360" y="114" text-anchor="middle" font-family="Segoe UI,Helvetica Neue,Arial,sans-serif"
        font-size="13" fill="#a8aebb" letter-spacing="1.6">多平台点歌 · 官方账号登录 · 无损音质 · 完整语音条</text>
</svg>
"""


def main() -> None:
    out = Path(__file__).parent
    for name, (label, value, color) in BADGES.items():
        path = out / f"{name}.svg"
        path.write_text(badge(label, value, color), encoding="utf-8")
        print("wrote", path.name)
    path = out.parent / "banner.svg"
    path.write_text(banner(), encoding="utf-8")
    print("wrote", path.name)


if __name__ == "__main__":
    main()
