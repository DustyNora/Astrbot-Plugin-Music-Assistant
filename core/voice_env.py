"""语音依赖环境：检测与一键安装 pilk（QQ 官方语音条的 silk 转码库）。

AstrBot 适配器发送 QQ 官方语音条前会先把音频转成腾讯 silk 格式，这一步
依赖 ``pilk``。缺它时适配器把语音静默丢弃，用户只会看到
「无效 markdown content」。本模块让控制台能检测并一键补装，装完无需
重启——适配器每次发送时才 ``import pilk``。

ffmpeg 的检测/安装复用 :mod:`core.ffmpeg_installer`。
"""

from __future__ import annotations

import asyncio
import importlib
import importlib.metadata
import sys

from astrbot.api import logger

__all__ = ["check_pilk", "install_pilk"]

# pip 源按顺序尝试：官方 → 清华 → 阿里云（内网/海外环境至少一个能通）
_PYPI_MIRRORS = (
    "",
    "https://pypi.tuna.tsinghua.edu.cn/simple",
    "https://mirrors.aliyun.com/pypi/simple/",
)


def check_pilk() -> dict:
    """检测 pilk 是否可用。

    Returns:
        ``{"ok": bool, "version": str}``；未安装时 version 为空串。
    """
    try:
        import pilk  # noqa: F401
    except Exception:
        return {"ok": False, "version": ""}
    try:
        version = importlib.metadata.version("pilk")
    except Exception:
        version = ""
    return {"ok": True, "version": version}


async def install_pilk() -> dict:
    """用当前解释器的 pip 安装 pilk，多镜像重试。

    Returns:
        ``{"ok": bool, "version": str, "message": str}``。
    """
    errors: list[str] = []
    for index in _PYPI_MIRRORS:
        cmd = [sys.executable, "-m", "pip", "install", "--quiet", "pilk"]
        if index:
            cmd += ["-i", index]
        label = index or "PyPI 官方源"
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            try:
                output, _ = await asyncio.wait_for(proc.communicate(), timeout=300)
            except asyncio.TimeoutError:
                proc.kill()
                errors.append(f"{label}：超时")
                continue
            if proc.returncode == 0:
                importlib.invalidate_caches()
                status = check_pilk()
                if status["ok"]:
                    logger.info(f"pilk 安装成功（{label}）")
                    return {
                        "ok": True,
                        "version": status["version"],
                        "message": f"pilk 安装成功（{status['version'] or '未知版本'}）",
                    }
                errors.append(f"{label}：pip 成功但 import 失败")
                continue
            detail = (output or b"").decode("utf-8", "ignore").strip().splitlines()
            tail = detail[-1] if detail else f"exit {proc.returncode}"
            errors.append(f"{label}：{tail[:160]}")
        except Exception as exc:
            errors.append(f"{label}：{exc}")

    message = "pilk 安装失败（" + "；".join(errors[-3:]) + "），请手动安装后重试"
    logger.warning(message)
    return {"ok": False, "version": "", "message": message}
