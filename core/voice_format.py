"""语音条格式记忆。

不同平台（QQ / 企业微信 / 官方机器人）对 ``record`` 段的格式偏好不一样，
有的只吃 AMR，有的 MP3 更稳。与其让用户去猜，不如每次先按上次成功的格式发，
失败了自动换下一种，并把结果记下来，下次直接用对的。

记忆文件很小，只存平台名与格式，重启后依然有效。
"""

from __future__ import annotations

import json
from pathlib import Path

from astrbot.api import logger

__all__ = ["VoiceFormatMemory"]

_MAX_PLATFORMS = 20


class VoiceFormatMemory:
    """记录每个平台实际可用的语音条格式。"""

    def __init__(self, path: str | Path, candidates: tuple[str, ...]) -> None:
        self._path = Path(path)
        self._candidates = candidates
        self._data: dict[str, dict[str, object]] = self._load()

    def _load(self) -> dict[str, dict[str, object]]:
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(raw, dict):
            return {}
        data: dict[str, dict[str, object]] = {}
        for key, value in raw.items():
            if isinstance(value, dict):
                data[str(key)] = value
        return data

    def _save(self) -> None:
        if len(self._data) > _MAX_PLATFORMS:
            self._data = dict(list(self._data.items())[-_MAX_PLATFORMS:])
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._path.write_text(
                json.dumps(self._data, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except OSError as exc:
            logger.debug(f"语音格式记忆写入失败：{exc}")

    def order(self, platform: str) -> list[str]:
        """按历史结果排出发送顺序：已知可用的放最前，已知失败的放最后。"""
        entry = self._data.get(platform or "", {})
        ok = str(entry.get("ok") or "")
        bad = {str(item) for item in entry.get("bad") or []}  # type: ignore[union-attr]
        ordered: list[str] = []
        if ok in self._candidates:
            ordered.append(ok)
        ordered += [fmt for fmt in self._candidates if fmt != ok and fmt not in bad]
        ordered += [fmt for fmt in self._candidates if fmt not in ordered]
        return ordered

    def mark_ok(self, platform: str, fmt: str) -> None:
        """记录某个平台上实际发送成功的格式。"""
        entry = self._data.setdefault(platform or "", {})
        changed = entry.get("ok") != fmt
        entry["ok"] = fmt
        bad = [item for item in entry.get("bad") or [] if item != fmt]  # type: ignore[union-attr]
        if bad != entry.get("bad"):
            changed = True
        entry["bad"] = bad
        if changed:
            self._save()

    def mark_bad(self, platform: str, fmt: str) -> None:
        """记录某个平台上发送失败的格式，下次排到最后。"""
        entry = self._data.setdefault(platform or "", {})
        bad = list(entry.get("bad") or [])  # type: ignore[arg-type]
        if fmt in bad and entry.get("ok") != fmt:
            return
        bad.append(fmt)
        entry["bad"] = bad[-4:]
        if entry.get("ok") == fmt:
            entry.pop("ok", None)
        self._save()

    def describe(self) -> dict[str, str]:
        """返回 ``平台 -> 可用格式`` 概览，供状态命令展示。"""
        return {
            platform: str(entry.get("ok") or "未知")
            for platform, entry in self._data.items()
            if entry.get("ok")
        }
