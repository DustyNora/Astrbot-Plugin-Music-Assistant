"""纯 Python 解析 LX JavaScript 脚本的元信息与能力声明。

社区 LX 音源脚本通常以一段 ``@name/@version/@author/@description``
注释开头，并通过 ``sourceConfig`` 或 ``EVENT_NAMES.inited`` 的
``sources`` 声明各平台支持的动作与音质。导入本地脚本、从 URL 拉取脚本
时需要在不执行 JS 的前提下读出这些信息，用于展示与生成音质链。
"""

from __future__ import annotations

import re
from typing import Any

_META_RE = re.compile(r"^\s*\*?\s*@(name|version|author|description|homepage)\s+(.*)$", re.IGNORECASE)
_SOURCE_BLOCK_RE = re.compile(
    r"""['"]?([a-z][a-z0-9_]{1,15})['"]?\s*:\s*\{([^{}]*?)\}""",
    re.IGNORECASE | re.DOTALL,
)
_QUALITY_LIST_RE = re.compile(
    r"""(?:qualitys|qualities)\s*:\s*\[([^\]]*)\]""",
    re.IGNORECASE,
)
_QUOTED_RE = re.compile(r"""['"]([^'"]+)['"]""")
_ACTIONS_RE = re.compile(r"""actions\s*:\s*\[([^\]]*)\]""")
_RUNTIME_HINT_RE = re.compile(
    r"""EVENT_NAMES\s*\.\s*request|globalThis\s*\.\s*lx|handleGetMusicUrl""",
    re.IGNORECASE,
)
_HTML_RE = re.compile(r"^\s*(?:<!doctype\s+html|<html\b|<head\b|<body\b)", re.IGNORECASE)


def looks_like_script(text: str | None) -> bool:
    """粗略判断响应是否为 JavaScript 文本而非 HTML/JSON 错误页。"""
    body = str(text or "")
    if not body.strip():
        return False
    if _HTML_RE.match(body):
        return False
    return bool(_RUNTIME_HINT_RE.search(body) or "function" in body or "=>" in body or "const " in body)


def parse_script_metadata(script: str | None) -> dict[str, str]:
    """读取脚本头部注释里的 @name / @version / @author / @description。"""
    text = str(script or "")
    result: dict[str, str] = {}
    head = text[:8000]
    for line in head.splitlines():
        match = _META_RE.match(line.strip())
        if not match:
            continue
        key = match.group(1).lower()
        value = match.group(2).strip().rstrip("*/").strip()
        if value and key not in result:
            result[key] = value[:200]
    return result


def parse_source_config(script: str | None) -> dict[str, tuple[str, ...]]:
    """提取 ``sourceConfig``/``sources`` 中各平台声明的音质列表。

    脚本里的每个平台对象形如
    ``wy: { name: '网易云', type: 'music', actions: ['musicUrl'], qualitys: [...] }``，
    对象内部一般不再嵌套大括号，因此用逐块正则即可稳定匹配，无需执行 JS。
    """
    text = str(script or "")
    if not text:
        return {}
    found: dict[str, tuple[str, ...]] = {}
    for name, body in _SOURCE_BLOCK_RE.findall(text):
        key = name.strip().lower()
        if key in ("sources", "sourceconfig", "info", "musicinfo", "options", "config"):
            continue
        quality_match = _QUALITY_LIST_RE.search(body)
        if not quality_match:
            continue
        actions_match = _ACTIONS_RE.search(body)
        if actions_match is not None:
            actions = [item.strip().lower() for item in _QUOTED_RE.findall(actions_match.group(1))]
            if actions and "musicurl" not in actions:
                continue
        qualities = tuple(
            dict.fromkeys(
                item.strip().lower()
                for item in _QUOTED_RE.findall(quality_match.group(1))
                if item.strip()
            )
        )
        if qualities:
            found[key] = qualities
    return found


def is_runtime_script(script: str | None) -> bool:
    """脚本是否实现了 LX 请求协议（需要 Node 运行时执行）。"""
    return bool(_RUNTIME_HINT_RE.search(str(script or "")))


def runtime_profile_from_script(script: str | None) -> dict[str, Any] | None:
    """从社区 LX 脚本解析出运行时所需的能力声明。

    Returns:
        包含 ``qualities`` / ``platforms`` / ``runtime`` / ``channels`` 的字典；
        不是可运行的 LX 脚本时返回 None。
    """
    text = str(script or "")
    if not is_runtime_script(text):
        return None
    qualities = parse_source_config(text)
    if not qualities:
        return None
    return {
        "runtime": "node",
        "channels": ["lx_runtime"],
        "platforms": tuple(qualities.keys()),
        "qualities": {key: tuple(values) for key, values in qualities.items()},
        "name": parse_script_metadata(text).get("name") or "",
    }


__all__ = [
    "is_runtime_script",
    "looks_like_script",
    "parse_script_metadata",
    "parse_source_config",
    "runtime_profile_from_script",
]
