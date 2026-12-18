# typed_config.py
from __future__ import annotations

import json
import re
from collections.abc import Mapping, MutableMapping
from pathlib import Path
from types import MappingProxyType, UnionType
from typing import Any, Union, get_args, get_origin, get_type_hints

from astrbot.api import logger
from astrbot.core.config.astrbot_config import AstrBotConfig
from astrbot.core.star.context import Context
from astrbot.core.utils.astrbot_path import (
    get_astrbot_plugin_data_path,
    get_astrbot_plugin_path,
    get_astrbot_temp_path,
)

from .fallback_plan import canonical_builtin_id
from .utils import LX_PLATFORM_LABELS

# 「关键词=平台」里允许写中文名或平台代码
_PLATFORM_ALIASES: dict[str, str] = {
    "网易": "wy",
    "网易云": "wy",
    "网易云音乐": "wy",
    "netease": "wy",
    "qq": "tx",
    "qq音乐": "tx",
    "qqmusic": "tx",
    "酷狗": "kg",
    "kugou": "kg",
    "酷我": "kw",
    "kuwo": "kw",
    "汽水": "qs",
    "汽水音乐": "qs",
    "咪咕": "mg",
    "migu": "mg",
}


class ConfigNode:
    _SCHEMA_CACHE: dict[type, dict[str, type]] = {}
    _FIELDS_CACHE: dict[type, set[str]] = {}

    @classmethod
    def _schema(cls) -> dict[str, type]:
        return cls._SCHEMA_CACHE.setdefault(cls, get_type_hints(cls))

    @classmethod
    def _fields(cls) -> set[str]:
        return cls._FIELDS_CACHE.setdefault(
            cls,
            {k for k in cls._schema() if not k.startswith("_")},
        )

    @staticmethod
    def _is_optional(tp: type) -> bool:
        if get_origin(tp) in (Union, UnionType):
            return type(None) in get_args(tp)
        return False

    def __init__(self, data: MutableMapping[str, Any]):
        object.__setattr__(self, "_data", data)
        object.__setattr__(self, "_children", {})
        for key, tp in self._schema().items():
            if key.startswith("_"):
                continue
            if key in data:
                continue
            if hasattr(self.__class__, key):
                continue
            if self._is_optional(tp):
                continue
            logger.warning(f"[config:{self.__class__.__name__}] miss key: {key}")

    def __getattr__(self, key: str) -> Any:
        if key in self._fields():
            value = self._data.get(key)
            tp = self._schema().get(key)

            if isinstance(tp, type) and issubclass(tp, ConfigNode):
                children: dict[str, ConfigNode] = self.__dict__["_children"]
                if key not in children:
                    if not isinstance(value, MutableMapping):
                        raise TypeError(
                            f"[config:{self.__class__.__name__}] "
                            f"key {key} need dict but {type(value).__name__}"
                        )
                    children[key] = tp(value)
                return children[key]

            return value

        if key in self.__dict__:
            return self.__dict__[key]

        raise AttributeError(key)

    def __setattr__(self, key: str, value: Any) -> None:
        if key in self._fields():
            self._data[key] = value
            return
        object.__setattr__(self, key, value)

    def raw_data(self) -> Mapping[str, Any]:
        return MappingProxyType(self._data)

    def save_config(self) -> None:

        if not isinstance(self._data, AstrBotConfig):
            raise RuntimeError(
                f"{self.__class__.__name__}.save_config() only support AstrBotConfig"
            )
        self._data.save_config()


class ConfigNodeContainer:
    """Wrap a template-list configuration as named platform nodes."""

    def __init__(
        self,
        nodes: list[dict[str, Any]],
        item_cls: type[ConfigNode],
        key_name: str = "__template_key",
    ):
        self._nodes: dict[str, ConfigNode] = {}
        for node in nodes:
            key = node.get(key_name)
            if not key:
                logger.warning(f"[music] miss {key_name}, skip platform config")
                continue
            if key in self._nodes:
                logger.warning(f"[music] duplicate platform config: {key}")
            self._nodes[key] = item_cls(node)

    def __getattr__(self, name: str) -> ConfigNode:
        if name in self._nodes:
            return self._nodes[name]
        raise AttributeError(name)

    def __iter__(self):
        return iter(self._nodes.values())

    def keys(self):
        return self._nodes.keys()

    def items(self):
        return self._nodes.items()


class _LxPlayerData(MutableMapping[str, Any]):
    """Live view over ``lx_settings`` presented as a platform player item.

    The LX source keeps its settings under ``lx_settings`` in the AstrBot
    config, while the runtime expects a platform node. Delegating reads and
    writes to the underlying config dict keeps both views in sync and makes
    changes from the WebUI or the plugin config panel persist with
    ``save_config()``.
    """

    _VIRTUAL_DEFAULTS: Mapping[str, Any] = MappingProxyType(
        {
            "__template_key": "lx",
            "enable": True,
            "priority": 1,
            "trigger_words": [],
            "default_sub_source": "auto",
        }
    )

    def __init__(self, data: MutableMapping[str, Any]):
        self._data = data

    def __getitem__(self, key: str) -> Any:
        if key in self._data:
            value = self._data[key]
            if value is not None:
                return value
        if key in self._VIRTUAL_DEFAULTS:
            return self._VIRTUAL_DEFAULTS[key]
        raise KeyError(key)

    def __setitem__(self, key: str, value: Any) -> None:
        if key == "__template_key":
            return
        self._data[key] = value

    def __delitem__(self, key: str) -> None:
        self._data.pop(key, None)

    def __iter__(self):
        return iter(set(self._data) | set(self._VIRTUAL_DEFAULTS))

    def __len__(self) -> int:
        return len(set(self._data) | set(self._VIRTUAL_DEFAULTS))

    def get(self, key: str, default: Any = None) -> Any:
        try:
            return self[key]
        except KeyError:
            return default


class MusicPlayerItem(ConfigNode):
    """Configuration for one music source platform."""

    __template_key: str
    enable: bool
    priority: int
    trigger_words: list[str]
    default_sub_source: str | None
    base_url: str | None
    subscription_url: str | None
    builtin_source: str | None
    api_token: str | None
    region: str | None
    uin: str | None
    cookies: str | None
    proxy: str | None
    enc_sec_key: str | None
    enc_params: str | None
    quality: str | None
    search_order: str | None
    music_only: bool | None
    compat_mp4: bool | None

    @property
    def name(self) -> str:
        return self._data.get("__template_key", "")


class MusicPlayerConfig(ConfigNodeContainer):
    """Typed collection of configured music source platforms."""

    netease: MusicPlayerItem
    kuwo: MusicPlayerItem
    qqmusic: MusicPlayerItem
    kugou: MusicPlayerItem
    bilibili: MusicPlayerItem
    lx: MusicPlayerItem

    def __init__(self, nodes: list[dict[str, Any]]):
        super().__init__(nodes, item_cls=MusicPlayerItem)

    def platforms(self) -> list[str]:
        return list(self._nodes.keys())

    def enabled_platforms(self) -> list[str]:
        return [name for name, config in self._nodes.items() if config.enable]


class SearchConfig(ConfigNode):
    song_prefixes: str
    song_limit: int
    select_modes: list[str]
    cards_per_row: int
    timeout: int
    recall_select: bool


class SendConfig(ConfigNode):
    send_modes: list[str]
    onebot_direct_audio: bool
    ark_key: str
    button_platforms: list[str]
    markdown_platforms: list[str]
    record_unsupported: list[str]
    file_unsupported: list[str]
    enable_comments: bool
    enable_lyrics: bool
    lyrics_background: str
    lyrics_card_ratio: str
    lyrics_card_show_lyrics: bool
    return_play_song_result: bool
    voice_transcode: bool
    voice_format: str
    voice_max_seconds: int
    voice_payload: str
    ffmpeg_path: str
    ffmpeg_auto_install: bool


class LxSettings(ConfigNode):
    """Global settings for the single LX music source."""

    quality: str | None
    quality_fallback_mode: str | None
    subscription_url: str | None
    builtin_source: str | None
    api_token: str | None
    base_url: str | None
    proxy: str | None
    platform_order: str | None
    script_order: str | None
    platform_sources: str | None
    fallback_strategy: str | None
    auto_probe: bool | None
    auto_probe_hour: int | None
    auto_probe_apply: bool | None


class PluginConfig(ConfigNode):
    listening_room_url: str
    search_config: SearchConfig
    send_config: SendConfig
    lx_settings: LxSettings
    platforms: list[dict[str, Any]] | None

    _plugin_name: str = "astrbot_plugin_music"

    def __init__(self, config: AstrBotConfig, context: Context):
        super().__init__(config)
        self.context = context
        self.plugin_dir = Path(get_astrbot_plugin_path()) / self._plugin_name
        self.font_path = self.plugin_dir / "fonts" / "SourceHanSansSC-Regular.otf"
        self.temp_dir = Path(get_astrbot_temp_path())
        self.data_dir = Path(get_astrbot_plugin_data_path()) / self._plugin_name
        self.db_path = self.data_dir / "music.db"
        self._schema_data: dict[str, Any] | None = None

        # Migrate saved mode values to the keys used by the WebUI options.
        select_modes = [
            mode.partition("(")[0].strip() for mode in self.search_config.select_modes
        ]
        send_modes = [
            mode.partition("(")[0].strip() for mode in self.send_config.send_modes
        ]
        send_modes = ["native_card" if mode == "card" else mode for mode in send_modes]
        if (
            select_modes != self.search_config.select_modes
            or send_modes != self.send_config.send_modes
        ):
            self.search_config.select_modes = select_modes
            self.send_config.send_modes = send_modes
            self.save_config()

        changed = self._migrate_song_prefixes()
        changed = self._normalize_platforms() or changed
        changed = self._migrate_lx_source_ids() or changed
        if changed:
            self.save_config()

        lx_data = (
            self.lx_settings._data
            if isinstance(getattr(self.lx_settings, "_data", None), MutableMapping)
            else self._data.setdefault("lx_settings", {})
        )
        # Keep every configured platform (including disabled ones) in the
        # collection: WebUI/console can show and re-enable them, while
        # MusicService still filters by ``enabled_platforms()`` on startup.
        # Entries are the raw dicts inside AstrBotConfig (not copies), so
        # toggling enable/priority persists on save_config().
        self._players = MusicPlayerConfig(
            [_LxPlayerData(lx_data), *list(self.platforms or [])]
        )

    def _conf_schema_data(self) -> dict[str, Any]:
        """Load and cache the plugin's configuration schema."""
        if self._schema_data is None:
            schema_path = self.plugin_dir / "_conf_schema.json"
            if not schema_path.is_file():
                schema_path = Path(__file__).resolve().parents[1] / "_conf_schema.json"
            self._schema_data = json.loads(
                schema_path.read_text(encoding="utf-8-sig")
            )
        return self._schema_data

    def _template_defaults(self, section: str) -> list[dict[str, Any]]:
        """Build default template-list entries from the WebUI schema."""
        templates = self._conf_schema_data().get(section, {}).get("templates", {})
        defaults: list[dict[str, Any]] = []
        for key, template in templates.items():
            item: dict[str, Any] = {"__template_key": key}
            for field, definition in template.get("items", {}).items():
                if "default" in definition:
                    item[field] = definition["default"]
            defaults.append(item)
        return defaults

    def _migrate_lx_source_ids(self) -> bool:
        """把旧版分散的聚合音源 ID 迁移成统一的「聚合音源」。"""
        lx_data = getattr(self.lx_settings, "_data", None)
        if not isinstance(lx_data, MutableMapping):
            return False
        changed = False

        raw_builtin = lx_data.get("builtin_source")
        if isinstance(raw_builtin, str):
            migrated = canonical_builtin_id(raw_builtin)
            if migrated != raw_builtin:
                lx_data["builtin_source"] = migrated
                changed = True

        raw_script = lx_data.get("script_order")
        if isinstance(raw_script, str) and raw_script.strip():
            tokens = [
                part.strip()
                for part in raw_script.replace("，", ",").split(",")
                if part.strip()
            ]
            mapped = [canonical_builtin_id(part) for part in tokens]
            deduped = list(dict.fromkeys(mapped))
            if deduped != tokens:
                lx_data["script_order"] = ",".join(deduped)
                changed = True

        raw_sources = lx_data.get("platform_sources")
        if isinstance(raw_sources, str) and raw_sources.strip():
            entries: list[str] = []
            entries_changed = False
            for raw in raw_sources.replace("，", ",").split(","):
                token = raw.strip()
                if not token:
                    continue
                if "=" not in token:
                    entries.append(token)
                    continue
                platform, _, script = token.partition("=")
                entry = f"{platform.strip()}={canonical_builtin_id(script)}"
                entries.append(entry)
                if entry != token:
                    entries_changed = True
            if entries_changed:
                lx_data["platform_sources"] = ",".join(entries)
                changed = True
        return changed

    def _migrate_song_prefixes(self) -> bool:
        """把旧版 template_list 里的点歌命令迁移成一行一个的文本。"""
        current = str(self.search_config.song_prefixes or "").strip()
        legacy = self._data.get("song_platforms")
        if current or not isinstance(legacy, list) or not legacy:
            return False

        lines: list[str] = []
        for item in sorted(legacy, key=lambda entry: int(entry.get("priority") or 1)):
            if not item.get("enable", True):
                continue
            prefix = str(item.get("prefix") or "").strip()
            if not prefix:
                continue
            key = str(item.get("__template_key") or "all")
            lines.append(f"{prefix}=" + ("" if key == "all" else key))
        if not lines:
            return False

        self.search_config.song_prefixes = "\n".join(lines)
        self._data.pop("song_platforms", None)
        logger.info(f"[music] 已迁移点歌命令：{', '.join(lines)}")
        return True

    def song_prefix_routes(self) -> list[tuple[str, str | None]]:
        """解析「关键词=平台」列表，返回 (关键词, LX 子源) 供命令注册使用。"""
        text = self.search_config.raw_data().get("song_prefixes")
        if text is None:
            # 旧配置里没有这一项时，用 schema 的默认关键词兜底
            items = self._conf_schema_data().get("search_config", {}).get("items", {})
            text = items.get("song_prefixes", {}).get("default", "")

        routes: list[tuple[str, str | None]] = []
        seen: set[str] = set()
        for raw in str(text or "").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            parts = re.split(r"[=＝:：]", line, maxsplit=1)
            prefix = parts[0].strip()
            if not prefix:
                continue
            target = parts[1].strip().lower() if len(parts) > 1 else ""
            target = _PLATFORM_ALIASES.get(target, target)
            if target in ("", "all", "全部"):
                sub_source = None
            elif target in LX_PLATFORM_LABELS:
                sub_source = target
            else:
                logger.warning(f"[music] 未知平台「{target}」，点歌命令「{prefix}」已忽略")
                continue
            key = prefix.lower()
            if key in seen:
                logger.warning(f"[music] 重复的点歌命令「{prefix}」，已保留第一条")
                continue
            seen.add(key)
            routes.append((prefix, sub_source))
        return routes

    def _normalize_platforms(self) -> bool:
        """Normalize the official platform entries used as music sources."""
        defaults = self._template_defaults("platforms")
        default_map = {item["__template_key"]: item for item in defaults}
        original = list(self.platforms or [])
        if not original:
            self.platforms = [dict(item) for item in defaults]
            return True

        changed = False
        normalized: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in original:
            key = item.get("__template_key")
            if key not in default_map:
                logger.warning(f"[music] removed unknown music platform: {key}")
                changed = True
                continue
            if key in seen:
                logger.warning(f"[music] duplicate music platform: {key}")
                changed = True
                continue
            seen.add(key)
            merged = dict(default_map[key])
            merged.update(item)
            merged["priority"] = int(merged.get("priority") or 1)
            normalized.append(merged)

        normalized.sort(key=lambda item: item["priority"])
        if original != normalized:
            changed = True
        self.platforms = normalized
        return changed

    @property
    def players(self) -> MusicPlayerConfig:
        return self._players

    @property
    def real_song_limit(self) -> int:
        if "single" in self.search_config.select_modes:
            return 1
        return self.search_config.song_limit
