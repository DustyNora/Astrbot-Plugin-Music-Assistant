"""离线测试的公共准备。

让 `tests/` 下的用例可以直接 `import core.xxx`；本地未安装 AstrBot 时
提供最小的 `astrbot.*` 替身，便于在没有完整运行环境时跑单元测试。
"""

from __future__ import annotations

import importlib
import logging
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _module(name: str, *, package: bool = False) -> types.ModuleType:
    module = types.ModuleType(name)
    if package:
        module.__path__ = []  # type: ignore[attr-defined]
    sys.modules[name] = module
    return module


def _install_astrbot_stub() -> None:
    """Register the minimal AstrBot surface used by the plugin modules."""
    astrbot = _module("astrbot", package=True)
    api = _module("astrbot.api")
    api.logger = logging.getLogger("astrbot-test")  # type: ignore[attr-defined]
    astrbot.api = api  # type: ignore[attr-defined]

    core = _module("astrbot.core", package=True)
    astrbot.core = core  # type: ignore[attr-defined]

    config_pkg = _module("astrbot.core.config", package=True)
    core.config = config_pkg  # type: ignore[attr-defined]
    astrbot_config = _module("astrbot.core.config.astrbot_config")

    class AstrBotConfig(dict):
        def save_config(self) -> None:  # pragma: no cover - 仅占位
            return None

    astrbot_config.AstrBotConfig = AstrBotConfig  # type: ignore[attr-defined]
    config_pkg.astrbot_config = astrbot_config  # type: ignore[attr-defined]

    star = _module("astrbot.core.star", package=True)
    core.star = star  # type: ignore[attr-defined]
    star_context = _module("astrbot.core.star.context")

    class Context:  # pragma: no cover - 仅占位
        pass

    star_context.Context = Context  # type: ignore[attr-defined]
    star.context = star_context  # type: ignore[attr-defined]

    utils = _module("astrbot.core.utils", package=True)
    core.utils = utils  # type: ignore[attr-defined]
    astrbot_path = _module("astrbot.core.utils.astrbot_path")
    astrbot_path.get_astrbot_plugin_data_path = lambda: str(ROOT / ".test-data")
    astrbot_path.get_astrbot_plugin_path = lambda: str(ROOT.parent)
    astrbot_path.get_astrbot_temp_path = lambda: str(ROOT / ".test-tmp")
    utils.astrbot_path = astrbot_path  # type: ignore[attr-defined]

    web = _module("astrbot.api.web")
    api.web = web  # type: ignore[attr-defined]

    star_api = _module("astrbot.api.star")
    api.star = star_api  # type: ignore[attr-defined]

    class _StarContext:  # pragma: no cover - 仅占位
        pass

    star_api.Context = _StarContext  # type: ignore[attr-defined]
    star_api.Star = getattr(star_api, "Star", _StarContext)  # type: ignore[attr-defined]

    class _Request:  # pragma: no cover - 仅占位
        query: dict[str, str] = {}
        method = "GET"

        async def json(self, default=None):
            return default

    web.request = _Request()  # type: ignore[attr-defined]
    web.json_response = lambda payload, status_code=200: {
        "status": status_code,
        "payload": payload,
    }  # type: ignore[attr-defined]
    web.error_response = lambda message, status_code=400: {
        "status": status_code,
        "error": message,
    }  # type: ignore[attr-defined]


def _install_message_stubs() -> None:
    """补齐 `core/sender.py` 导入时需要的消息与事件模块。

    这些类只在发送阶段用到，离线测试只需要它们存在即可。
    """
    for package in (
        "astrbot.api",
        "astrbot.core",
        "astrbot.core.message",
        "astrbot.core.platform",
        "astrbot.core.platform.sources",
        "astrbot.core.platform.sources.aiocqhttp",
        "astrbot.core.platform.sources.qqofficial",
    ):
        module = sys.modules.get(package)
        if module is None:
            module = _module(package, package=True)
        if not getattr(module, "__path__", None):
            module.__path__ = []  # type: ignore[attr-defined]

    event_module = _ensure_module("astrbot.api.event")
    event_module.AstrMessageEvent = getattr(
        event_module, "AstrMessageEvent", type("AstrMessageEvent", (), {})
    )
    event_module.filter = getattr(event_module, "filter", _module("astrbot.api.event.filter"))

    components = _ensure_module("astrbot.api.message_components")
    for name in ("Image", "Record", "File", "Plain", "Button", "ActionRow"):
        setattr(components, name, getattr(components, name, type(name, (), {})))

    core_components = _ensure_module("astrbot.core.message.components")
    for name in ("Image", "Record", "File", "Plain", "Button", "ActionRow"):
        setattr(core_components, name, getattr(core_components, name, type(name, (), {})))

    result_module = _ensure_module("astrbot.core.message.message_event_result")
    result_module.MessageChain = getattr(
        result_module, "MessageChain", type("MessageChain", (), {})
    )

    aiocqhttp = _ensure_module(
        "astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event"
    )
    aiocqhttp.AiocqhttpMessageEvent = getattr(
        aiocqhttp, "AiocqhttpMessageEvent", type("AiocqhttpMessageEvent", (), {})
    )
    qqofficial = _ensure_module(
        "astrbot.core.platform.sources.qqofficial.qqofficial_message_event"
    )
    qqofficial.QQOfficialMessageEvent = getattr(
        qqofficial, "QQOfficialMessageEvent", type("QQOfficialMessageEvent", (), {})
    )

    for name in ("botpy", "botpy.message", "botpy.http"):
        module = _ensure_module(name, package=name == "botpy")
        if name == "botpy.message":
            module.Message = getattr(module, "Message", type("Message", (), {}))
        if name == "botpy.http":
            module.Route = getattr(module, "Route", type("Route", (), {}))


def _ensure_module(name: str, *, package: bool = False) -> types.ModuleType:
    """按需创建模块，已存在时直接复用。"""
    module = sys.modules.get(name)
    if module is None:
        module = _module(name, package=package)
    return module


def _ensure(module_name: str, builder) -> None:
    try:  # pragma: no cover - 真实环境无需替身
        importlib.import_module(module_name)
    except ModuleNotFoundError:
        builder()


_ensure("astrbot.api", _install_astrbot_stub)
for _name in (
    "astrbot.core",
    "astrbot.core.config.astrbot_config",
    "astrbot.core.star.context",
    "astrbot.core.utils.astrbot_path",
):
    _ensure(_name, _install_astrbot_stub)

_install_message_stubs()


@pytest.fixture(autouse=True)
def offline_audio_probe(monkeypatch):
    """离线测试默认关闭下载前的 2 KB 可播放性预检。

    大量用例指向 `https://cdn.example.com/...` 之类的假地址，真发请求既慢
    又不稳定；需要验证预检本身的用例自己把开关打开并替换会话即可。
    """
    from core.platform.base import BaseMusicPlayer

    monkeypatch.setattr(BaseMusicPlayer, "AUDIO_PROBE_ENABLED", False, raising=False)
    return None
