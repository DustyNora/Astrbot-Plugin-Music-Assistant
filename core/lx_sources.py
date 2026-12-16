"""Locally imported LX sources kept beside the plugin database.

An LX script carries the service endpoint and card key the adapter needs; only
that metadata is read at runtime, the script itself is never executed. Imported
files therefore live in ``<data_dir>/lx_sources`` together with a small index
that remembers names, parsed metadata, and which entry is active.
"""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any

from astrbot.api import logger

MAX_SCRIPT_BYTES = 2 * 1024 * 1024
MAX_SOURCES = 32
INDEX_NAME = "index.json"


class LxSourceStore:
    """Manage imported LX scripts and the active selection."""

    def __init__(self, data_dir: Path):
        self.root = Path(data_dir) / "lx_sources"
        self.index_path = self.root / INDEX_NAME

    # ---------- index ----------

    def _read_index(self) -> dict[str, Any]:
        """Load the index, tolerating a missing or truncated file."""
        try:
            raw = json.loads(self.index_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"active": "", "items": []}
        if not isinstance(raw, dict):
            return {"active": "", "items": []}
        items = raw.get("items")
        clean = (
            [item for item in items if isinstance(item, dict) and item.get("id")]
            if isinstance(items, list)
            else []
        )
        active = raw.get("active")
        return {
            "active": active if isinstance(active, str) else "",
            "items": clean,
        }

    def _write_index(self, data: dict[str, Any]) -> None:
        """Write the index atomically so a crash cannot empty the list."""
        self.root.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
        temp = self.index_path.with_name(f"{INDEX_NAME}.tmp")
        temp.write_text(payload, encoding="utf-8")
        temp.replace(self.index_path)

    def items(self) -> list[dict[str, Any]]:
        """Return every imported source, newest first."""
        entries = self._read_index()["items"]
        return sorted(entries, key=lambda item: item.get("imported_at", 0), reverse=True)

    def active_id(self) -> str:
        """Return the id of the selected import, or an empty string."""
        return self._read_index()["active"]

    def active(self) -> dict[str, Any] | None:
        """Return the selected import when its script file still exists."""
        index = self._read_index()
        active = index["active"]
        if not active:
            return None
        for item in index["items"]:
            if item.get("id") == active:
                if self._script_path(item).is_file():
                    return item
                logger.warning(f"LX local source file is missing: {active}")
                return None
        return None

    def read_script(self, item_id: str) -> str | None:
        """Return the script text of one import, or None when it is gone."""
        for item in self._read_index()["items"]:
            if item.get("id") == item_id:
                return self._read_text(item)
        return None

    # ---------- mutations ----------

    def add(
        self,
        script: str,
        *,
        name: str,
        api_base: str,
        card_key: str,
        platforms: list[str],
        qualities: dict[str, list[str]],
        runtime: str = "",
        source_url: str = "",
        version: str = "",
        author: str = "",
        description: str = "",
    ) -> dict[str, Any]:
        """Store a script and select it, replacing an identical earlier import.

        Raises:
            ValueError: If the script is empty, too large, or the list is full.
        """
        if not isinstance(script, str) or not script.strip():
            raise ValueError("脚本内容为空")
        if len(script.encode("utf-8")) > MAX_SCRIPT_BYTES:
            raise ValueError("脚本超过 2 MB，无法导入")

        index = self._read_index()
        digest = hashlib.sha1(script.encode("utf-8")).hexdigest()[:10]
        item_id = f"local_{digest}"
        known = {item.get("id") for item in index["items"]}
        if item_id not in known and len(index["items"]) >= MAX_SOURCES:
            raise ValueError(f"最多保存 {MAX_SOURCES} 个本地音源，请先删除不需要的")

        item: dict[str, Any] = {
            "id": item_id,
            "name": (name or "").strip()[:40] or f"本地音源 {digest[:4]}",
            "file": f"{item_id}.js",
            "api_base": api_base,
            "card_key": card_key,
            "platforms": list(platforms),
            "qualities": {key: list(values) for key, values in qualities.items()},
            "bytes": len(script.encode("utf-8")),
            "imported_at": int(time.time()),
            "sha256": hashlib.sha256(script.encode("utf-8")).hexdigest(),
        }
        for key, value in (
            ("runtime", runtime),
            ("source_url", source_url),
            ("version", version),
            ("author", author),
            ("description", description),
        ):
            text = str(value or "").strip()
            if text:
                item[key] = text[:400]
        self.root.mkdir(parents=True, exist_ok=True)
        self._script_path(item).write_text(script, encoding="utf-8", newline="")

        items = [entry for entry in index["items"] if entry.get("id") != item_id]
        items.append(item)
        self._write_index({"active": item_id, "items": items})
        return item

    def remove(self, item_id: str) -> bool:
        """Delete one import and its script; clears the selection if needed."""
        index = self._read_index()
        kept = [item for item in index["items"] if item.get("id") != item_id]
        if len(kept) == len(index["items"]):
            return False
        for item in index["items"]:
            if item.get("id") == item_id:
                try:
                    self._script_path(item).unlink()
                except OSError:
                    pass
        active = index["active"] if index["active"] != item_id else ""
        self._write_index({"active": active, "items": kept})
        return True

    def set_active(self, item_id: str) -> None:
        """Select an import; an empty id falls back to the configured source.

        Raises:
            ValueError: If the requested id is not an existing import.
        """
        index = self._read_index()
        if item_id and not any(item.get("id") == item_id for item in index["items"]):
            raise ValueError("本地音源不存在")
        self._write_index({"active": item_id, "items": index["items"]})

    # ---------- files ----------

    def _script_path(self, item: dict[str, Any]) -> Path:
        name = Path(str(item.get("file") or "")).name
        return self.root / name

    def _read_text(self, item: dict[str, Any]) -> str | None:
        path = self._script_path(item)
        try:
            return path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            logger.warning(f"LX local script could not be read: {path.name}: {exc}")
            return None


def autofill_service_url(cfg: Any, info: dict[str, Any]) -> str | None:
    """Backfill the matched service URL into an empty ``lx_settings.base_url``.

    The effective endpoint is resolved at runtime (subscription > imported >
    built-in > manual). Writing it back makes the matched value visible and
    editable in the plugin config page; a manual value always wins later.

    Returns the backfilled URL, or ``None`` when nothing was written — either
    because the user already configured one, or because a subscription owns
    the endpoint (its address can change and must not be cached into config).
    """
    if info.get("subscription") or info.get("pending"):
        return None
    matched = str(info.get("api_base") or "").strip()
    if not matched:
        return None
    settings = getattr(cfg, "lx_settings", None)
    if settings is None:
        return None
    if str(getattr(settings, "base_url", "") or "").strip():
        return None
    settings.base_url = matched
    return matched
