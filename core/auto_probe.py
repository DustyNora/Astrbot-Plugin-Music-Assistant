"""每天定时在后台低占用探测音源，并自动切到解析覆盖最好的内置音源。

探测本身由 :class:`core.source_probe.SourceProbe` 完成（子平台三路并发、
音质逐档、通道逐个），这里只负责「什么时候跑」和「跑完怎么办」：

1. 按 ``lx_settings.auto_probe_hour`` 算出下一个本地整点，睡到点再跑；
2. 跑完用 :meth:`SourceProbe.pick_best_source` 选出覆盖最广、音质最高的内置音源；
3. ``auto_probe_apply`` 打开时调用 ``player.activate_builtin`` 切过去并持久化配置，
   否则只把结果写进 ``<data_dir>/lx_auto_probe.json`` 供控制台查看。

调度器不持有会话或任务，``run_forever`` 由插件在启动时 ``create_task``，
``terminate`` 时取消即可。
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from astrbot.api import logger

from .source_probe import SourceProbe

STATE_NAME = "lx_auto_probe.json"
"""自动检测结果落盘文件名，放在插件数据目录下。"""

DEFAULT_HOUR = 4
"""默认检测时间：凌晨 4 点，避开点歌高峰。"""

MIN_DELAY_SECONDS = 60.0
"""最短等待时间，防止时钟回拨或刚跑完又立刻重跑。"""


def _clamp_hour(value: Any) -> int:
    """把配置里的小时钳到 0-23，非法值回落到默认。"""
    try:
        hour = int(value)
    except (TypeError, ValueError):
        return DEFAULT_HOUR
    return min(23, max(0, hour))


def next_run_at(now: float, hour: int, minute: int = 0) -> float:
    """返回下一个 ``hour:minute``（本地时间）的时间戳。

    今天这个点还没到就用今天，已经过了就顺延到明天。

    Args:
        now: 当前时间戳。
        hour: 目标小时 0-23。
        minute: 目标分钟 0-59。

    Returns:
        下一次运行的时间戳。
    """
    hour = _clamp_hour(hour)
    minute = min(59, max(0, int(minute)))
    current = datetime.fromtimestamp(now)
    target = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= current:
        target += timedelta(days=1)
    return target.timestamp()


def read_auto_state(data_dir: str | Path | None) -> dict[str, Any] | None:
    """读取上一次自动检测的结果，没有或损坏时返回 None。"""
    if not data_dir:
        return None
    path = Path(data_dir) / STATE_NAME
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    state = dict(data)
    ran_at = int(state.get("ran_at") or 0)
    state["age"] = max(0, int(time.time() - ran_at)) if ran_at else 0
    return state


class AutoProbeScheduler:
    """定时探测音源并按需自动切换的调度器。"""

    def __init__(
        self,
        cfg: Any,
        probe: SourceProbe,
        player_getter: Callable[[], Any],
        persist: Callable[[], None] | None = None,
    ):
        self.cfg = cfg
        self.probe = probe
        self._player_getter = player_getter
        self._persist = persist
        self.last_state: dict[str, Any] | None = read_auto_state(
            getattr(cfg, "data_dir", None)
        )

    # ---------- 配置 ----------

    @property
    def _settings(self) -> Any:
        return getattr(self.cfg, "lx_settings", None)

    @property
    def enabled(self) -> bool:
        """是否开启每天自动检测。"""
        return bool(getattr(self._settings, "auto_probe", False))

    @property
    def hour(self) -> int:
        """检测时间（本地小时）。"""
        return _clamp_hour(getattr(self._settings, "auto_probe_hour", DEFAULT_HOUR))

    @property
    def auto_apply(self) -> bool:
        """检测完成后是否自动切换内置音源。"""
        return bool(getattr(self._settings, "auto_probe_apply", True))

    @property
    def state_path(self) -> Path | None:
        data_dir = getattr(self.cfg, "data_dir", None)
        return Path(data_dir) / STATE_NAME if data_dir else None

    # ---------- 执行 ----------

    def _save_state(self, state: dict[str, Any]) -> None:
        self.last_state = state
        path = self.state_path
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temp = path.with_suffix(".tmp")
            temp.write_text(
                json.dumps(state, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            temp.replace(path)
        except OSError as exc:
            logger.warning(f"音源自动检测结果保存失败：{exc}")

    async def run_once(self) -> dict[str, Any]:
        """立即执行一次全量探测，并按配置切换到最优音源。

        Returns:
            本次结果：``best``/``applied``/``platforms`` 等字段。
        """
        player = self._player_getter()
        if player is None:
            state = {"ran_at": int(time.time()), "ok": False, "error": "内置音源不可用"}
            self._save_state(state)
            return state

        logger.info("音源自动检测开始：后台并发探测全部内置音源")
        result = await self.probe.run(player, source_id="auto")
        best = SourceProbe.pick_best_source(result) or ""
        current = str(
            getattr(player.platform_cfg, "builtin_source", "") or ""
        ).strip().lower()
        applied = ""
        if best and best != current and self.auto_apply:
            try:
                player.activate_builtin(best)
                applied = best
                if self._persist is not None:
                    await asyncio.to_thread(self._persist)
            except Exception as exc:  # noqa: BLE001 - 切换失败保留原音源
                logger.warning(f"自动切换内置音源失败：{exc}")
                applied = ""

        state = {
            "ran_at": int(time.time()),
            "ok": bool(result.get("ok")),
            "best": best,
            "current": current,
            "applied": applied,
            "platforms": {
                platform: str(info.get("source") or "")
                for platform, info in (result.get("best") or {}).items()
            },
        }
        self._save_state(state)
        if applied:
            logger.info(f"音源自动检测完成：已切换到 {applied}")
        elif best:
            logger.info(f"音源自动检测完成：最优音源 {best}（未切换）")
        else:
            logger.warning("音源自动检测完成：没有探测到可用音源")
        return state

    async def run_forever(self) -> None:
        """按天等待并执行检测，直到任务被取消。"""
        while True:
            if not self.enabled:
                # 关闭状态下不排程，隔十分钟再看一次配置（WebUI 可随时打开）
                await asyncio.sleep(600)
                continue
            now = time.time()
            delay = max(MIN_DELAY_SECONDS, next_run_at(now, self.hour) - now)
            logger.info(f"音源自动检测已排程：{delay / 3600:.1f} 小时后运行")
            try:
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                raise
            if not self.enabled:
                continue
            try:
                await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 单次失败不终止排程
                logger.warning(f"音源自动检测失败：{exc}")


__all__ = ["AutoProbeScheduler", "next_run_at", "read_auto_state", "STATE_NAME"]
