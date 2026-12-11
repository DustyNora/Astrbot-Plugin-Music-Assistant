"""生成插件图标：Apple Music 的 squircle 轮廓 + 双音符，浅绿配色。

形状直接沿用 Apple Music 图标（转角是连续曲率，不用自己近似）；
配色跟控制台一致：浅色渐变底（#ffffff → #e4f2ea）+ 微信绿音符（#07c160），
浅底在深色侧栏上也立得住，缩到 32px 仍能看清符头和符杠。

输出：
    assets/logo.svg       矢量源，任意尺寸不失真
    logo.png              256px，插件市场图标
    views/music/logo.png  128px，控制台左上角

用法：python assets/logo.py（栅格化需要本机有 Chrome 或 Edge）
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
SVG_PATH = ROOT / "assets" / "logo.svg"

# 底色：很浅的灰绿渐变，左上亮右下略沉，避免一大片死白
TILE_TOP = "#ffffff"
TILE_BOTTOM = "#d7ecdf"
# 音符：微信绿，上亮下深
NOTE_TOP = "#2ed47f"
NOTE_BOTTOM = "#07c160"

BODY = (
    "M360 112.61c0-4.3 0-8.6-.02-12.9-.02-3.62-.06-7.24-.16-10.86-.21-7.89-.68-15.84-2.08-23.64"
    "-1.42-7.92-3.75-15.29-7.41-22.49a75.63 75.63 0 0 0-33.06-33.05c-7.19-3.66-14.56-5.98-22.47-7.41"
    "C287 .86 279.04.39 271.15.18c-3.62-.1-7.24-.14-10.86-.16-4.3-.02-8.6-.02-12.9-.02H112.61"
    "c-4.3 0-8.6 0-12.9.02-3.62.02-7.24.06-10.86.16C80.96.4 73 .86 65.2 2.27"
    "c-7.92 1.42-15.28 3.75-22.47 7.41A75.63 75.63 0 0 0 9.67 42.73c-3.66 7.2-5.99 14.57-7.41 22.49"
    "C.86 73.02.39 80.98.18 88.86.08 92.48.04 96.1.02 99.72 0 104.01 0 108.31 0 112.61v134.77"
    "c0 4.3 0 8.6.02 12.9.02 3.62.06 7.24.16 10.86.21 7.89.68 15.84 2.08 23.64 1.42 7.92 3.75 15.29 7.41 22.49"
    "a75.63 75.63 0 0 0 33.06 33.05c7.19 3.66 14.56 5.98 22.47 7.41 7.8 1.4 15.76 1.87 23.65 2.08"
    " 3.62.1 7.24.14 10.86.16 4.3.03 8.6.02 12.9.02h134.77c4.3 0 8.6 0 12.9-.02 3.62-.02 7.24-.06 10.86-.16"
    " 7.89-.21 15.85-.68 23.65-2.08 7.92-1.42 15.28-3.75 22.47-7.41a75.63 75.63 0 0 0 33.06-33.05"
    "c3.66-7.2 5.99-14.57 7.41-22.49 1.4-7.8 1.87-15.76 2.08-23.64.1-3.62.14-7.24.16-10.86"
    ".03-4.3.02-8.6.02-12.9V112.61z"
)

NOTE = (
    "M254.5 55c-.87.08-8.6 1.45-9.53 1.64l-107 21.59-.04.01c-2.79.59-4.98 1.58-6.67 3"
    "-2.04 1.71-3.17 4.13-3.6 6.95-.09.6-.24 1.82-.24 3.62v133.92c0 3.13-.25 6.17-2.37 8.76"
    "s-4.74 3.37-7.81 3.99l-6.99 1.41c-8.84 1.78-14.59 2.99-19.8 5.01-4.98 1.93-8.71 4.39-11.68 7.51"
    "-5.89 6.17-8.28 14.54-7.46 22.38.7 6.69 3.71 13.09 8.88 17.82 3.49 3.2 7.85 5.63 12.99 6.66"
    " 5.33 1.07 11.01.7 19.31-.98 4.42-.89 8.56-2.28 12.5-4.61 3.9-2.3 7.24-5.37 9.85-9.11"
    " 2.62-3.75 4.31-7.92 5.24-12.35.96-4.57 1.19-8.7 1.19-13.26V142.81c0-6.22 1.76-7.86 6.78-9.08"
    " 0 0 88.94-17.94 93.09-18.75 5.79-1.11 8.52.54 8.52 6.61v79.29c0 3.14-.03 6.32-2.17 8.92"
    "-2.12 2.59-4.74 3.37-7.81 3.99l-6.99 1.41c-8.84 1.78-14.59 2.99-19.8 5.01-4.98 1.93-8.71 4.39-11.68 7.51"
    "-5.89 6.17-8.49 14.54-7.67 22.38.7 6.69 3.92 13.09 9.09 17.82 3.49 3.2 7.85 5.56 12.99 6.6"
    " 5.33 1.07 11.01.69 19.31-.98 4.42-.89 8.56-2.22 12.5-4.55 3.9-2.3 7.24-5.37 9.85-9.11"
    " 2.62-3.75 4.31-7.92 5.24-12.35.96-4.57 1-8.7 1-13.26V64.46c.02-6.16-3.23-9.96-9.02-9.46"
)


def svg(size: int = 1024) -> str:
    """Return the icon as an SVG document.

    Args:
        size: Width and height attribute in pixels.
    """
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 361 361"'
        f' width="{size}" height="{size}">'
        "<defs>"
        '<linearGradient id="tile" x1="30" y1="10" x2="330" y2="351"'
        ' gradientUnits="userSpaceOnUse">'
        f'<stop offset="0" stop-color="{TILE_TOP}"/>'
        f'<stop offset="1" stop-color="{TILE_BOTTOM}"/>'
        "</linearGradient>"
        '<linearGradient id="note" x1="180" x2="180" y1="60" y2="300"'
        ' gradientUnits="userSpaceOnUse">'
        f'<stop offset="0" stop-color="{NOTE_TOP}"/>'
        f'<stop offset="1" stop-color="{NOTE_BOTTOM}"/>'
        "</linearGradient>"
        '<linearGradient id="sheen" x1="180" x2="180" y1="0" y2="200"'
        ' gradientUnits="userSpaceOnUse">'
        '<stop offset="0" stop-color="#ffffff" stop-opacity=".09"/>'
        '<stop offset="1" stop-color="#ffffff" stop-opacity="0"/>'
        "</linearGradient>"
        f'<clipPath id="body"><path d="{BODY}"/></clipPath>'
        "</defs>"
        f'<path d="{BODY}" fill-rule="evenodd" clip-rule="evenodd" fill="url(#tile)"/>'
        '<g clip-path="url(#body)">'
        '<rect x="0" y="0" width="361" height="200" fill="url(#sheen)"/>'
        "</g>"
        f'<path d="{BODY}" fill="none" stroke="#ffffff" stroke-opacity=".08" stroke-width="2"/>'
        f'<path d="{NOTE}" fill-rule="evenodd" clip-rule="evenodd" fill="url(#note)"/>'
        "</svg>\n"
    )


def find_browser() -> str | None:
    """Return a Chromium-based browser path usable for headless rendering."""
    for candidate in (
        shutil.which("chrome"),
        shutil.which("msedge"),
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/usr/bin/google-chrome",
        "/usr/bin/chromium",
    ):
        if candidate and Path(candidate).is_file():
            return str(candidate)
    return None


def render(size: int) -> Image.Image:
    """Rasterise the SVG at one square size with a transparent backdrop.

    Args:
        size: Output edge length in pixels.

    Returns:
        RGBA image of the icon.
    """
    browser = find_browser()
    if browser is None:
        raise SystemExit("未找到 Chrome 或 Edge，无法栅格化图标")
    with tempfile.TemporaryDirectory() as tmp:
        page = Path(tmp) / "icon.svg"
        page.write_text(svg(size), encoding="utf-8")
        shot = Path(tmp) / "icon.png"
        subprocess.run(
            [
                browser,
                "--headless=new",
                "--disable-gpu",
                "--hide-scrollbars",
                "--force-device-scale-factor=1",
                "--default-background-color=00000000",
                f"--window-size={size},{size}",
                "--virtual-time-budget=1500",
                f"--screenshot={shot}",
                page.as_uri(),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=120,
        )
        return Image.open(shot).convert("RGBA").crop((0, 0, size, size))


def main() -> None:
    """Write the SVG source plus the two PNG sizes the plugin ships."""
    SVG_PATH.parent.mkdir(parents=True, exist_ok=True)
    SVG_PATH.write_text(svg(), encoding="utf-8")

    large = render(1024)
    large.resize((256, 256), Image.LANCZOS).save(ROOT / "logo.png", optimize=True)
    large.resize((128, 128), Image.LANCZOS).save(
        ROOT / "views" / "music" / "logo.png", optimize=True
    )
    print("logo.svg / logo.png(256) / views/music/logo.png(128)")


if __name__ == "__main__":
    main()
