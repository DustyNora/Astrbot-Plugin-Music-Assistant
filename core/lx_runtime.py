"""Run LX JavaScript sources through a restricted Node bridge.

LX sources register an ``EVENT_NAMES.request`` handler and use the host's
callback-style ``request`` function. The bridge preserves that API while all
outbound HTTP traffic is mediated by the Python adapter.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import shutil
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit

from astrbot.api import logger

RequestHandler = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]


def is_public_http_url(value: str) -> bool:
    """Reject malformed URLs and obvious local/private network targets."""
    try:
        text = str(value)
        if not text or len(text) > 2048 or any(ord(char) < 32 for char in text):
            return False
        parsed = urlsplit(text)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
            return False
        if parsed.username is not None or parsed.password is not None:
            return False
        # Accessing port validates malformed/non-numeric ports.
        port = parsed.port
        if port is not None and not 1 <= port <= 65535:
            return False
        host = parsed.hostname.rstrip(".").lower()
        if (
            host in {"localhost", "localhost.localdomain"}
            or host.endswith((".localhost", ".local", ".internal", ".lan", ".onion"))
        ):
            return False
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            # Reject malformed host labels; actual DNS results are validated by
            # the owning adapter before it opens a connection.
            if not host or any(not label or len(label) > 63 for label in host.split(".")):
                return False
            return True
        return address.is_global
    except (TypeError, ValueError):
        return False


def _source_supports(init: Any, source: str, quality: str) -> bool:
    """Require the script's inited event to declare this source and quality."""
    if not isinstance(init, dict):
        return False
    sources = init.get("sources")
    if not isinstance(sources, dict):
        return False
    metadata = sources.get(source)
    if not isinstance(metadata, dict):
        return False
    actions = metadata.get("actions")
    if isinstance(actions, list) and "musicUrl" not in actions:
        return False
    declared = metadata.get("qualitys")
    if declared is None:
        declared = metadata.get("qualities")
    if isinstance(declared, list) and declared:
        wanted = quality.strip().lower()
        if wanted not in {str(item).strip().lower() for item in declared}:
            return False
    return True


def _extract_url(value: Any, depth: int = 0) -> str | None:
    """Extract the first HTTP(S) playback URL from common LX result shapes."""
    if depth > 5:
        return None
    if isinstance(value, str):
        text = value.strip()
        return text if text.lower().startswith(("http://", "https://")) else None
    if isinstance(value, list):
        for item in value:
            found = _extract_url(item, depth + 1)
            if found:
                return found
        return None
    if isinstance(value, dict):
        for key in ("url", "musicUrl", "playUrl", "play_url", "src", "data"):
            found = _extract_url(value.get(key), depth + 1)
            if found:
                return found
    return None


class LxRuntimeRunner:
    """Invoke one LX source request in a permission-restricted Node process."""

    DEFAULT_TIMEOUT = 35.0
    MAX_SCRIPT_BYTES = 2 * 1024 * 1024
    MAX_RPC_REQUESTS = 96
    MAX_RPC_MESSAGE_BYTES = 2 * 1024 * 1024
    MAX_RPC_CONCURRENCY = 8

    def __init__(self, bridge_path: Path | None = None) -> None:
        self.bridge_path = bridge_path or Path(__file__).with_name("lx_runtime_bridge.js")
        self._node = shutil.which("node") or shutil.which("nodejs")
        self._warned_unavailable = False

    @property
    def available(self) -> bool:
        """Whether the host has Node.js and the bridge file is present."""
        return bool(self._node and self.bridge_path.is_file())

    async def resolve(
        self,
        script: str,
        *,
        source: str,
        music_info: dict[str, Any],
        quality: str,
        request_handler: RequestHandler,
        timeout: float | None = None,
    ) -> str | None:
        """Resolve a playback URL and service HTTP requests over RPC."""
        if not self.available:
            if not self._warned_unavailable:
                logger.warning("LX 运行时音源需要 Node.js，当前环境未找到 node")
                self._warned_unavailable = True
            return None
        if not isinstance(script, str) or not script.strip():
            return None
        try:
            script_bytes = script.encode("utf-8")
        except UnicodeEncodeError:
            logger.warning("LX 运行时脚本包含无效字符，拒绝执行")
            return None
        if len(script_bytes) > self.MAX_SCRIPT_BYTES:
            logger.warning("LX 运行时脚本超过 2 MB，拒绝执行")
            return None

        try:
            payload = json.dumps(
                {
                    "script": script,
                    "source": str(source),
                    "quality": str(quality),
                    "musicInfo": music_info,
                },
                ensure_ascii=False,
                separators=(",", ":"),
                default=str,
            ).encode("utf-8") + b"\n"
        except (TypeError, ValueError):
            logger.warning("LX 运行时请求参数无法序列化")
            return None
        if len(payload) > self.MAX_RPC_MESSAGE_BYTES:
            logger.warning("LX 运行时请求参数超过大小限制")
            return None

        env = {
            key: value
            for key, value in os.environ.items()
            if key.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP"}
        }
        bridge = str(self.bridge_path.resolve())
        try:
            process = await asyncio.create_subprocess_exec(
                self._node,
                "--permission",
                f"--allow-fs-read={bridge}",
                bridge,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
                cwd=str(Path(os.getenv("TEMP") or os.getenv("TMP") or ".").resolve()),
                limit=self.MAX_RPC_MESSAGE_BYTES + 4096,
            )
        except (OSError, ValueError) as exc:
            logger.warning(
                f"LX 运行时启动失败（需要支持 Node 权限模式的版本）：{type(exc).__name__}: {exc}"
            )
            return None

        assert process.stdin is not None
        assert process.stdout is not None
        assert process.stderr is not None
        loop = asyncio.get_running_loop()
        deadline = loop.time() + float(timeout or self.DEFAULT_TIMEOUT)
        request_count = 0
        write_lock = asyncio.Lock()
        rpc_semaphore = asyncio.Semaphore(self.MAX_RPC_CONCURRENCY)
        rpc_tasks: set[asyncio.Task] = set()
        stderr_tail = bytearray()

        async def drain_stderr() -> None:
            while True:
                chunk = await process.stderr.read(4096)
                if not chunk:
                    return
                stderr_tail.extend(chunk)
                if len(stderr_tail) > 8192:
                    del stderr_tail[:-8192]

        stderr_task = asyncio.create_task(drain_stderr())

        async def send_rpc_reply(message: dict[str, Any]) -> None:
            line = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode(
                "utf-8"
            ) + b"\n"
            if len(line) > self.MAX_RPC_MESSAGE_BYTES:
                line = json.dumps(
                    {"id": message.get("id"), "error": "RPC response too large"},
                    separators=(",", ":"),
                ).encode("utf-8") + b"\n"
            async with write_lock:
                process.stdin.write(line)
                await process.stdin.drain()

        async def service_request(message: dict[str, Any]) -> None:
            request_id = message.get("id")
            try:
                url = str(message.get("url") or "")
                if not is_public_http_url(url):
                    raise ValueError("请求地址无效或指向本机/内网")
                options = message.get("options")
                options = options if isinstance(options, dict) else {}
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise asyncio.TimeoutError
                async with rpc_semaphore:
                    result = await asyncio.wait_for(
                        request_handler(url, options), timeout=min(18.0, remaining)
                    )
                await send_rpc_reply({"id": request_id, "response": result})
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - pass request errors to LX callback
                try:
                    await send_rpc_reply(
                        {"id": request_id, "error": f"{type(exc).__name__}: {exc}"}
                    )
                except (BrokenPipeError, ConnectionError, OSError):
                    pass

        result_url: str | None = None
        try:
            process.stdin.write(payload)
            await process.stdin.drain()
            while True:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise asyncio.TimeoutError
                line = await asyncio.wait_for(process.stdout.readline(), timeout=remaining)
                if not line:
                    break
                if len(line) > self.MAX_RPC_MESSAGE_BYTES:
                    raise ValueError("LX 运行时返回数据超过大小限制")
                try:
                    message = json.loads(line.decode("utf-8", errors="replace"))
                except json.JSONDecodeError:
                    continue
                if not isinstance(message, dict):
                    continue
                if message.get("type") == "request":
                    request_count += 1
                    if request_count > self.MAX_RPC_REQUESTS:
                        raise ValueError("LX 运行时 HTTP 请求次数超过限制")
                    task = asyncio.create_task(service_request(message))
                    rpc_tasks.add(task)
                    task.add_done_callback(rpc_tasks.discard)
                    continue
                if message.get("type") == "result":
                    if message.get("ok"):
                        url = _extract_url(message.get("url"))
                        init = message.get("init")
                        if (
                            url
                            and len(url) <= 2048
                            and is_public_http_url(url)
                            and _source_supports(init, str(source), str(quality))
                        ):
                            result_url = url
                        elif url and not _source_supports(init, str(source), str(quality)):
                            logger.debug(
                                f"LX 运行时脚本未声明 {source}/{quality}，拒绝采用返回结果"
                            )
                    elif message.get("error"):
                        logger.debug(f"LX 运行时解析未成功：{message['error']}")
                    break
        except asyncio.TimeoutError:
            logger.debug("LX 运行时解析超时")
        except asyncio.CancelledError:
            raise
        except (BrokenPipeError, ConnectionError, OSError, ValueError) as exc:
            logger.debug(f"LX 运行时通信失败：{type(exc).__name__}: {exc}")
        finally:
            for task in tuple(rpc_tasks):
                task.cancel()
            if rpc_tasks:
                await asyncio.gather(*rpc_tasks, return_exceptions=True)
            if process.returncode is None:
                process.kill()
            try:
                await asyncio.wait_for(process.wait(), timeout=2.0)
            except (asyncio.TimeoutError, ProcessLookupError):
                pass
            try:
                await asyncio.wait_for(stderr_task, timeout=1.0)
            except asyncio.TimeoutError:
                stderr_task.cancel()
                await asyncio.gather(stderr_task, return_exceptions=True)
            if stderr_tail:
                text = stderr_tail.decode("utf-8", errors="replace").strip()
                if text:
                    logger.debug(f"LX 运行时日志：{text[-1000:]}")
        return result_url


__all__ = ["LxRuntimeRunner", "is_public_http_url"]
