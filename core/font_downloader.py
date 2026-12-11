"""渲染字体在线下载：把内置常用字子集升级为完整字库。

安装包内置的 ``SourceHanSansSC-Regular.otf`` 是 GB2312 常用字子集
（约 1.9 MiB），生僻字会渲染为空白。本模块从思源黑体官方仓库下载
**简中完整版**（全 CJK 字符覆盖，约 13.5 MiB）原地替换同名文件，
让歌词卡的生僻字也能正常显示。

下载完成后需要**重载插件**——歌词渲染器实例会缓存字体句柄。
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import aiohttp
from astrbot.api import logger

__all__ = ["check_font", "download_full_font"]

# 大小超过该值即视为完整字库（子集约 1.9 MiB，完整版 > 8 MiB）
_FULL_SIZE_BYTES = 8 * 1024 * 1024
# OTF/CFF 字体魔数（"OTTO"）
_OTTO_MAGIC = b"OTTO"

# 完整版直链：思源黑体官方仓库 release 分支，简中语言版（全字符覆盖）。
# 按国内可达性排序：jsDelivr 双 CDN → ghfast 镜像 → GitHub 直连。
_FONT_PATH = "adobe-fonts/source-han-sans@release/OTF/SimplifiedChinese/SourceHanSansSC-Regular.otf"
_SOURCES: tuple[tuple[str, str], ...] = (
    ("jsDelivr (testingcf)", f"https://testingcf.jsdelivr.net/gh/{_FONT_PATH}"),
    ("jsDelivr", f"https://cdn.jsdelivr.net/gh/{_FONT_PATH}"),
    ("ghfast 镜像", f"https://ghfast.top/https://raw.githubusercontent.com/adobe-fonts/source-han-sans/release/OTF/SimplifiedChinese/SourceHanSansSC-Regular.otf"),
    ("GitHub 直连", "https://raw.githubusercontent.com/adobe-fonts/source-han-sans/release/OTF/SimplifiedChinese/SourceHanSansSC-Regular.otf"),
)


def check_font(font_path: str | Path) -> dict:
    """报告当前渲染字体状态。

    Returns:
        ``{"ok": bool, "size_mb": float, "full": bool}``。
        ``full`` 为 True 表示已是完整字库，无需再下载。
    """
    path = Path(font_path)
    if not path.is_file():
        return {"ok": False, "size_mb": 0.0, "full": False}
    size = path.stat().st_size
    return {
        "ok": True,
        "size_mb": round(size / 1024 / 1024, 1),
        "full": size >= _FULL_SIZE_BYTES,
    }


async def download_full_font(font_path: str | Path) -> dict:
    """下载简中完整版字体，多源重试，校验后原子替换 ``font_path``。

    Returns:
        ``{"ok": bool, "message": str, "size_mb": float}``。
    """
    dest = Path(font_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_suffix(dest.suffix + ".part")

    errors: list[str] = []
    for label, url in _SOURCES:
        try:
            size = await _fetch(url, part)
            _validate(part)
        except Exception as exc:
            part.unlink(missing_ok=True)
            errors.append(f"{label}：{exc}")
            continue
        part.replace(dest)
        size_mb = round(size / 1024 / 1024, 1)
        logger.info(f"完整字体下载成功（{label}，{size_mb} MiB）")
        return {
            "ok": True,
            "message": f"完整字体下载成功（{size_mb} MiB），请重载插件后生效",
            "size_mb": size_mb,
        }

    message = "完整字体下载失败（" + "；".join(errors[-3:]) + "），可稍后重试或手动下载替换"
    logger.warning(message)
    return {"ok": False, "message": message, "size_mb": 0.0}


async def _fetch(url: str, target: Path) -> int:
    """流式下载 ``url`` 到 ``target``，返回字节数。"""
    timeout = aiohttp.ClientTimeout(total=600, sock_read=60)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(url) as resp:
            resp.raise_for_status()
            expected = resp.headers.get("Content-Length")
            received = 0
            with target.open("wb") as handle:
                async for chunk in resp.content.iter_chunked(256 * 1024):
                    handle.write(chunk)
                    received += len(chunk)
    if expected and int(expected) != received:
        raise ValueError(f"下载不完整（{received}/{expected} 字节）")
    return received


def _validate(path: Path) -> None:
    """校验下载产物：大小、OTF 魔数、PIL 可加载。"""
    size = path.stat().st_size
    if size < _FULL_SIZE_BYTES:
        raise ValueError(f"文件过小（{size} 字节），不像完整字体")
    with path.open("rb") as handle:
        if handle.read(4) != _OTTO_MAGIC:
            raise ValueError("不是有效的 OTF 字体文件")
    from PIL import ImageFont

    with path.open("rb") as handle:
        ImageFont.truetype(handle, 32)  # 试载验证可解析
