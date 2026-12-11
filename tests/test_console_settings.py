"""WebUI 快捷设置与语音环境接口的测试。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.music_store import MusicStore
from core.telemetry import Telemetry
from core.web_controller import (
    SETTINGS_SECTIONS,
    WebController,
    _setting_in,
    _setting_out,
)


def test_settings_sections_are_well_formed() -> None:
    """白名单定义自身要自洽：类型合法、键唯一、选项齐全。"""
    seen: set[tuple[str, str]] = set()
    for section in SETTINGS_SECTIONS:
        assert section["key"] and section["title"]
        for item in section["items"]:
            assert (section["key"], item["key"]) not in seen
            seen.add((section["key"], item["key"]))
            assert item["type"] in {"bool", "int", "select", "multi"}
            if item["type"] in {"select", "multi"}:
                assert item["options"], item["key"]


def test_setting_in_validates_and_coerces() -> None:
    bool_item = {"type": "bool", "label": "开关"}
    assert _setting_in(bool_item, True) is True
    with pytest.raises(ValueError):
        _setting_in(bool_item, 1)

    int_item = {"type": "int", "label": "数量", "min": 1, "max": 20}
    assert _setting_in(int_item, 100) == 20
    assert _setting_in(int_item, 0) == 1
    with pytest.raises(ValueError):
        _setting_in(int_item, "5")

    select_item = {"type": "select", "label": "格式", "options": ["auto", "mp3"]}
    assert _setting_in(select_item, "mp3") == "mp3"
    with pytest.raises(ValueError):
        _setting_in(select_item, "flac")

    multi_item = {
        "type": "multi",
        "label": "方式",
        "options": ["a", "b", "c"],
    }
    assert _setting_in(multi_item, ["b", "a", "b"]) == ["b", "a"]
    with pytest.raises(ValueError):
        _setting_in(multi_item, [])
    with pytest.raises(ValueError):
        _setting_in(multi_item, ["x"])


def test_setting_out_normalizes() -> None:
    assert _setting_out({"type": "multi", "options": ["a", "b"]}, ["a", "x", None]) == ["a"]
    assert _setting_out({"type": "int", "min": 1, "max": 5}, 99) == 5
    assert _setting_out({"type": "int", "min": 1, "max": 5}, None) == 1
    assert _setting_out({"type": "bool", "options": []}, "yes") is True
    assert _setting_out({"type": "select", "options": ["auto"]}, "bogus") == "auto"


def _controller(tmp_path: Path, monkeypatch) -> WebController:
    from core import web_controller

    store = MusicStore(tmp_path / "music.db")
    monkeypatch.setattr(web_controller, "find_ffmpeg", lambda *_: "/bin/ffmpeg")

    controller = WebController.__new__(WebController)
    controller.cfg = SimpleNamespace(
        data_dir=tmp_path,
        db_path=tmp_path / "music.db",
        font_path=tmp_path / "missing.ttf",
        send_config=SimpleNamespace(
            send_modes=["ark_card"], ffmpeg_path="", voice_transcode=True
        ),
        search_config=SimpleNamespace(select_modes=["button"], song_limit=10),
        players=SimpleNamespace(),
        save_config=lambda: None,
    )
    controller.store = store
    controller.music_service = SimpleNamespace(telemetry=Telemetry())
    controller._started_at = 0.0
    controller._voice_install_lock = asyncio.Lock()
    return controller


@pytest.mark.asyncio
async def test_voice_env_reports_dependencies(tmp_path: Path, monkeypatch) -> None:
    from core import web_controller

    controller = _controller(tmp_path, monkeypatch)
    monkeypatch.setattr(
        web_controller,
        "list_encoders",
        lambda *_: _async_encoders(frozenset({"libmp3lame"})),
    )
    monkeypatch.setattr(
        web_controller, "check_pilk", lambda: {"ok": False, "version": ""}
    )

    response = await controller.console_voice_env()
    payload = response["payload"]

    assert payload["pilk"] == {"ok": False, "version": ""}
    assert payload["font"] == {"ok": False, "size_mb": 0.0, "full": False}
    assert payload["ffmpeg"] == {
        "found": True,
        "path": "/bin/ffmpeg",
        "amr": False,
        "mp3": True,
    }
    assert payload["voice_transcode"] is True


async def _async_encoders(value: frozenset[str]) -> frozenset[str]:
    return value


@pytest.mark.asyncio
async def test_settings_get_returns_sections(tmp_path: Path, monkeypatch) -> None:
    controller = _controller(tmp_path, monkeypatch)
    response = await controller.console_settings()
    payload = response["payload"]

    keys = {section["key"]: section for section in payload["sections"]}
    assert set(keys) == {"send_config", "search_config"}
    voice_format = next(
        item for item in keys["send_config"]["items"] if item["key"] == "voice_format"
    )
    assert voice_format["type"] == "select"
    assert voice_format["value"] in voice_format["options"]


@pytest.mark.asyncio
async def test_install_pilk_reports_failure(monkeypatch) -> None:
    from core import voice_env

    async def boom(*args, **kwargs):
        raise RuntimeError("no exec")

    monkeypatch.setattr(voice_env.asyncio, "create_subprocess_exec", boom)
    result = await voice_env.install_pilk()

    assert result["ok"] is False
    assert "pilk 安装失败" in result["message"]


@pytest.mark.asyncio
async def test_install_pilk_success_via_mirror(monkeypatch) -> None:
    from core import voice_env

    created: list[list[str]] = []

    class _Proc:
        returncode = 0

        async def communicate(self):
            return b"", b""

    def fake_exec(*cmd, **kwargs):
        created.append(list(cmd))

        async def _make():
            return _Proc()

        return _make()

    monkeypatch.setattr(voice_env.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(
        voice_env, "check_pilk", lambda: {"ok": True, "version": "1.2.3"}
    )

    result = await voice_env.install_pilk()

    assert result == {
        "ok": True,
        "version": "1.2.3",
        "message": "pilk 安装成功（1.2.3）",
    }
    # 第一个源失败会继续尝试镜像，这里直接成功所以只调了一次
    assert len(created) == 1
    assert created[0][:4] == [voice_env.sys.executable, "-m", "pip", "install"]


def test_check_pilk_shape() -> None:
    from core.voice_env import check_pilk

    status = check_pilk()
    assert isinstance(status["ok"], bool)
    assert isinstance(status["version"], str)


# ---------------------------------------------------------------------------
# 字体在线下载
# ---------------------------------------------------------------------------


def test_check_font_classifies_subset_and_full(tmp_path: Path, monkeypatch) -> None:
    from core import font_downloader

    assert font_downloader.check_font(tmp_path / "none.otf") == {
        "ok": False, "size_mb": 0.0, "full": False,
    }

    subset = tmp_path / "font.otf"
    subset.write_bytes(b"OTTO" + b"\0" * 20)
    assert font_downloader.check_font(subset)["full"] is False

    monkeypatch.setattr(font_downloader, "_FULL_SIZE_BYTES", 10)
    status = font_downloader.check_font(subset)
    assert status["ok"] is True and status["full"] is True


@pytest.mark.asyncio
async def test_validate_accepts_real_font_and_rejects_junk(tmp_path, monkeypatch) -> None:
    """校验函数：真实 OTF 通过；垃圾数据/假魔数/体积不足均拒绝。"""
    from core import font_downloader

    real = Path("fonts/SourceHanSansSC-Regular.otf")
    monkeypatch.setattr(font_downloader, "_FULL_SIZE_BYTES", 100)

    good = tmp_path / "good.otf"
    good.write_bytes(real.read_bytes())
    font_downloader._validate(good)  # 不抛即通过

    junk = tmp_path / "junk.otf"
    junk.write_bytes(b"not a font" * 100)
    with pytest.raises(ValueError):
        font_downloader._validate(junk)

    magic = tmp_path / "magic.otf"
    magic.write_bytes(b"OTTO" + b"\0" * 100)
    with pytest.raises(Exception):  # 魔数对但 PIL 无法解析
        font_downloader._validate(magic)

    small = tmp_path / "small.otf"
    small.write_bytes(b"OTTO")
    with pytest.raises(ValueError):
        font_downloader._validate(small)


@pytest.mark.asyncio
async def test_download_full_font_replaces_after_validation(tmp_path, monkeypatch) -> None:
    from core import font_downloader

    async def fake_fetch(url: str, target: Path) -> int:
        target.write_bytes(b"OTTO" + b"\0" * 1024)
        return 1024

    called_validate = []

    def fake_validate(path: Path) -> None:
        called_validate.append(path)

    monkeypatch.setattr(font_downloader, "_fetch", fake_fetch)
    monkeypatch.setattr(font_downloader, "_validate", fake_validate)
    dest = tmp_path / "fonts" / "SourceHanSansSC-Regular.otf"

    result = await font_downloader.download_full_font(dest)

    assert result["ok"] is True
    assert "重载插件" in result["message"]
    assert dest.read_bytes()[:4] == b"OTTO"
    assert not dest.with_suffix(".otf.part").exists()
    assert called_validate == [dest.with_suffix(".otf.part")]


@pytest.mark.asyncio
async def test_download_full_font_tries_next_source_and_reports(tmp_path, monkeypatch) -> None:
    from core import font_downloader

    calls: list[str] = []

    good = Path("fonts/SourceHanSansSC-Regular.otf").read_bytes()

    async def flaky_fetch(url: str, target: Path) -> int:
        calls.append(url)
        if len(calls) == 1:
            target.write_bytes(b"junk")  # 第一个源给出坏数据
            return 4
        target.write_bytes(good)
        return len(good)

    monkeypatch.setattr(font_downloader, "_fetch", flaky_fetch)
    monkeypatch.setattr(font_downloader, "_FULL_SIZE_BYTES", 100)  # 用捆绑字体充当"完整版"
    dest = tmp_path / "fonts" / "font.otf"

    result = await font_downloader.download_full_font(dest)

    assert result["ok"] is True
    assert len(calls) == 2  # 第一个源校验失败后换了下一个源


@pytest.mark.asyncio
async def test_download_full_font_all_sources_fail(tmp_path, monkeypatch) -> None:
    from core import font_downloader

    async def boom(url: str, target: Path) -> int:
        raise OSError("network unreachable")

    monkeypatch.setattr(font_downloader, "_fetch", boom)
    dest = tmp_path / "fonts" / "font.otf"

    result = await font_downloader.download_full_font(dest)

    assert result["ok"] is False
    assert "下载失败" in result["message"]
    assert not dest.exists()
    assert not dest.with_suffix(".otf.part").exists()


@pytest.mark.asyncio
async def test_install_font_skips_when_already_full(tmp_path, monkeypatch) -> None:
    from core import web_controller

    controller = _controller(tmp_path, monkeypatch)
    monkeypatch.setattr(
        web_controller,
        "check_font",
        lambda *_: {"ok": True, "size_mb": 13.5, "full": True},
    )
    called = False

    async def should_not_run(*_args):
        nonlocal called
        called = True
        return {"ok": False, "message": "", "size_mb": 0.0}

    monkeypatch.setattr(web_controller, "download_full_font", should_not_run)

    response = await controller.console_voice_install.__wrapped__(controller) if False else None
    # 直接构造 POST payload
    import core.web_controller as wc

    class _Req:
        method = "POST"

        async def json(self, default=None):
            return {"target": "font"}

    monkeypatch.setattr(wc, "request", _Req())
    response = await controller.console_voice_install()
    payload = response["payload"]

    assert payload["ok"] is True
    assert "已是完整字库" in payload["message"]
    assert called is False


# ---------------------------------------------------------------------------
# 字体在线下载
# ---------------------------------------------------------------------------


def test_check_font_classifies_subset_and_full(tmp_path: Path, monkeypatch) -> None:
    from core import font_downloader

    assert font_downloader.check_font(tmp_path / "none.otf") == {
        "ok": False, "size_mb": 0.0, "full": False,
    }

    subset = tmp_path / "font.otf"
    subset.write_bytes(b"OTTO" + b"\0" * 20)
    assert font_downloader.check_font(subset)["full"] is False

    monkeypatch.setattr(font_downloader, "_FULL_SIZE_BYTES", 10)
    status = font_downloader.check_font(subset)
    assert status["ok"] is True and status["full"] is True


@pytest.mark.asyncio
async def test_validate_accepts_real_font_and_rejects_junk(tmp_path, monkeypatch) -> None:
    """校验函数：真实 OTF 通过；垃圾数据/假魔数/体积不足均拒绝。"""
    from core import font_downloader

    real = Path("fonts/SourceHanSansSC-Regular.otf")
    monkeypatch.setattr(font_downloader, "_FULL_SIZE_BYTES", 100)

    good = tmp_path / "good.otf"
    good.write_bytes(real.read_bytes())
    font_downloader._validate(good)  # 不抛即通过

    junk = tmp_path / "junk.otf"
    junk.write_bytes(b"not a font" * 100)
    with pytest.raises(ValueError):
        font_downloader._validate(junk)

    magic = tmp_path / "magic.otf"
    magic.write_bytes(b"OTTO" + b"\0" * 100)
    with pytest.raises(Exception):  # 魔数对但 PIL 无法解析
        font_downloader._validate(magic)

    small = tmp_path / "small.otf"
    small.write_bytes(b"OTTO")
    with pytest.raises(ValueError):
        font_downloader._validate(small)


@pytest.mark.asyncio
async def test_download_full_font_replaces_after_validation(tmp_path, monkeypatch) -> None:
    from core import font_downloader

    async def fake_fetch(url: str, target: Path) -> int:
        target.write_bytes(b"OTTO" + b"\0" * 1024)
        return 1024

    called_validate = []

    def fake_validate(path: Path) -> None:
        called_validate.append(path)

    monkeypatch.setattr(font_downloader, "_fetch", fake_fetch)
    monkeypatch.setattr(font_downloader, "_validate", fake_validate)
    dest = tmp_path / "fonts" / "SourceHanSansSC-Regular.otf"

    result = await font_downloader.download_full_font(dest)

    assert result["ok"] is True
    assert "重载插件" in result["message"]
    assert dest.read_bytes()[:4] == b"OTTO"
    assert not dest.with_suffix(".otf.part").exists()
    assert called_validate == [dest.with_suffix(".otf.part")]


@pytest.mark.asyncio
async def test_download_full_font_tries_next_source_and_reports(tmp_path, monkeypatch) -> None:
    from core import font_downloader

    calls: list[str] = []

    good = Path("fonts/SourceHanSansSC-Regular.otf").read_bytes()

    async def flaky_fetch(url: str, target: Path) -> int:
        calls.append(url)
        if len(calls) == 1:
            target.write_bytes(b"junk")  # 第一个源给出坏数据
            return 4
        target.write_bytes(good)
        return len(good)

    monkeypatch.setattr(font_downloader, "_fetch", flaky_fetch)
    monkeypatch.setattr(font_downloader, "_FULL_SIZE_BYTES", 100)  # 用捆绑字体充当"完整版"
    dest = tmp_path / "fonts" / "font.otf"

    result = await font_downloader.download_full_font(dest)

    assert result["ok"] is True
    assert len(calls) == 2  # 第一个源校验失败后换了下一个源


@pytest.mark.asyncio
async def test_download_full_font_all_sources_fail(tmp_path, monkeypatch) -> None:
    from core import font_downloader

    async def boom(url: str, target: Path) -> int:
        raise OSError("network unreachable")

    monkeypatch.setattr(font_downloader, "_fetch", boom)
    dest = tmp_path / "fonts" / "font.otf"

    result = await font_downloader.download_full_font(dest)

    assert result["ok"] is False
    assert "下载失败" in result["message"]
    assert not dest.exists()
    assert not dest.with_suffix(".otf.part").exists()


@pytest.mark.asyncio
async def test_install_font_skips_when_already_full(tmp_path, monkeypatch) -> None:
    from core import web_controller

    controller = _controller(tmp_path, monkeypatch)
    monkeypatch.setattr(
        web_controller,
        "check_font",
        lambda *_: {"ok": True, "size_mb": 13.5, "full": True},
    )
    called = False

    async def should_not_run(*_args):
        nonlocal called
        called = True
        return {"ok": False, "message": "", "size_mb": 0.0}

    monkeypatch.setattr(web_controller, "download_full_font", should_not_run)

    response = await controller.console_voice_install.__wrapped__(controller) if False else None
    # 直接构造 POST payload
    import core.web_controller as wc

    class _Req:
        method = "POST"

        async def json(self, default=None):
            return {"target": "font"}

    monkeypatch.setattr(wc, "request", _Req())
    response = await controller.console_voice_install()
    payload = response["payload"]

    assert payload["ok"] is True
    assert "已是完整字库" in payload["message"]
    assert called is False
