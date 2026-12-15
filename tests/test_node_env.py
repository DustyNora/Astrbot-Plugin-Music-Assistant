"""Node.js 运行环境检测与一键安装的离线用例。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from core import node_env
from core.node_env import _version_at_least_20, check_node, find_node


@pytest.fixture(autouse=True)
def _isolate_managed_dirs(monkeypatch):
    """防止本文件的托管目录注册污染其它测试的 find_node 结果。"""
    from core import audio_tools

    monkeypatch.setattr(audio_tools, "_MANAGED_DIRS", list(audio_tools._MANAGED_DIRS))


def test_version_gate():
    assert _version_at_least_20("22.11.0") is True
    assert _version_at_least_20("20.0.0") is True
    assert _version_at_least_20("18.20.0") is False
    assert _version_at_least_20("") is False
    assert _version_at_least_20("garbage") is False


def test_find_node_prefers_managed_then_path(tmp_path, monkeypatch):
    from core import audio_tools

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    managed = bin_dir / ("node.exe" if node_env.os.name == "nt" else "node")
    managed.write_bytes(b"")
    monkeypatch.setattr(audio_tools, "_MANAGED_DIRS", [bin_dir])
    monkeypatch.setattr(node_env.shutil, "which", lambda name: "/usr/bin/node")

    assert find_node() == str(managed)


def test_find_node_falls_back_to_path(tmp_path, monkeypatch):
    from core import audio_tools

    monkeypatch.setattr(audio_tools, "_MANAGED_DIRS", [])
    monkeypatch.setattr(node_env.shutil, "which", lambda name: "/usr/bin/node")
    assert find_node() == "/usr/bin/node"
    monkeypatch.setattr(node_env.shutil, "which", lambda name: None)
    assert find_node() is None


@pytest.mark.asyncio
async def test_check_node_missing(monkeypatch):
    monkeypatch.setattr(node_env, "find_node", lambda: None)
    result = await check_node()
    assert result == {"ok": False, "path": "", "version": "", "permission": False}


@pytest.mark.asyncio
async def test_check_node_reports_permission_capability(monkeypatch):
    async def fake_version(path: str) -> str:
        return "22.11.0"

    monkeypatch.setattr(node_env, "find_node", lambda: "/opt/node")
    monkeypatch.setattr(node_env, "_node_version", fake_version)
    result = await check_node()
    assert result == {
        "ok": True, "path": "/opt/node", "version": "22.11.0", "permission": True
    }


@pytest.mark.asyncio
async def test_install_node_skips_existing_usable(monkeypatch, tmp_path):
    from core import ffmpeg_installer

    bin_dir = ffmpeg_installer.managed_bin_dir(tmp_path)
    bin_dir.mkdir(parents=True, exist_ok=True)
    exe = bin_dir / ("node.exe" if node_env.os.name == "nt" else "node")
    exe.write_bytes(b"")

    async def fake_version(path: str) -> str:
        return "22.11.0"

    monkeypatch.setattr(node_env, "_node_version", fake_version)
    result = await node_env.install_node(tmp_path)
    assert result["ok"] is True
    assert "已就绪" in result["message"]


@pytest.mark.asyncio
async def test_voice_install_routes_node(tmp_path, monkeypatch):
    from core import web_controller

    controller = web_controller.WebController.__new__(web_controller.WebController)
    controller._voice_install_lock = asyncio.Lock()
    controller.cfg = SimpleNamespace(data_dir=tmp_path)

    called: list[str] = []

    async def fake_install(data_dir, *, force=False):
        called.append(str(data_dir))
        return {"ok": True, "version": "22.11.0", "message": "安装成功"}

    monkeypatch.setattr(web_controller, "install_node", fake_install)

    class _Req:
        async def json(self, default=None):
            return {"target": "node"}

    monkeypatch.setattr(web_controller, "request", _Req())
    response = await controller.console_voice_install()
    payload = response["payload"]
    assert payload["ok"] is True
    assert payload["target"] == "node"
    assert called == [str(tmp_path)]
