"""音源运行时启停与拖动排序的接口行为。"""

from pathlib import Path
from types import SimpleNamespace

import pytest

from core.music_service import MusicService


class _Players(dict):
    """模拟 ConfigNodeContainer：支持 keys() 与属性访问。"""

    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name) from None


def _service(tmp_path: Path, names: tuple[str, ...]) -> tuple[MusicService, dict]:
    saved: list[bool] = []
    nodes = _Players({name: SimpleNamespace(priority=i + 1, enable=True) for i, name in enumerate(names)})
    cfg = SimpleNamespace(players=nodes, save_config=lambda: saved.append(True))
    service = MusicService.__new__(MusicService)
    service.cfg = cfg
    service.players = []
    return service, saved


def _fake_player(name: str):
    return SimpleNamespace(
        platform=SimpleNamespace(name=name, display_name=name.upper()),
        close=None,
    )


def test_reorder_players_persists_priority(tmp_path: Path):
    service, saved = _service(tmp_path, ("netease", "kuwo", "lx"))

    service.reorder_players(["lx", "netease", "kuwo"])

    assert service.cfg.players["lx"].priority == 1
    assert service.cfg.players["netease"].priority == 2
    assert service.cfg.players["kuwo"].priority == 3
    assert saved == [True]


def test_reorder_players_rejects_partial_order(tmp_path: Path):
    service, saved = _service(tmp_path, ("netease", "kuwo"))

    with pytest.raises(ValueError):
        service.reorder_players(["netease"])  # 漏了 kuwo
    with pytest.raises(ValueError):
        service.reorder_players(["netease", "netease"])  # 重复
    assert saved == []


@pytest.mark.asyncio
async def test_set_player_enabled_disables_runtime_player(tmp_path: Path):
    service, saved = _service(tmp_path, ("netease",))
    player = _fake_player("netease")
    closed: list[str] = []
    player.close = lambda: closed.append("netease")
    service.players = [player]

    await service.set_player_enabled("netease", False)

    assert service.cfg.players["netease"].enable is False
    assert saved == [True]
    assert service.players == []
    assert closed == ["netease"]


@pytest.mark.asyncio
async def test_set_player_enabled_unknown_name(tmp_path: Path):
    service, saved = _service(tmp_path, ("netease",))

    with pytest.raises(ValueError):
        await service.set_player_enabled("nope", True)
    assert saved == []
