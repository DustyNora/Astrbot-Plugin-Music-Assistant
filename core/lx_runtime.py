"""Run LX JavaScript sources through a restricted Node bridge.

LX sources register an ``EVENT_NAMES.request`` handler and use the host's
callback-style ``request`` function. The bridge preserves that API while all
outbound HTTP traffic is mediated by the Python adapter.
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit

from astrbot.api import logger

from .quality import resolve_declared_quality, resolve_source_key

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
    """Require the script's inited event to declare this source and quality.

    平台与音质都允许别名：例如请求 ``qs`` 而脚本声明 ``sd``，或请求
    ``jymaster`` 而脚本声明 ``master``；但不会把未声明的更高档位当成支持。
    """
    if not isinstance(init, dict):
        return False
    sources = init.get("sources")
    if not isinstance(sources, dict):
        return False
    metadata = sources.get(source)
    if not isinstance(metadata, dict):
        resolved = resolve_source_key(sources, source)
        metadata = sources.get(resolved) if resolved else None
    if not isinstance(metadata, dict):
        return False
    actions = metadata.get("actions")
    if isinstance(actions, list) and "musicUrl" not in actions:
        return False
    declared = metadata.get("qualitys")
    if declared is None:
        declared = metadata.get("qualities")
    if isinstance(declared, list) and declared:
        if resolve_declared_quality(quality, declared) is None:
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
        for key in (
            "url",
            "musicUrl",
            "playUrl",
            "play_url",
            "hlsPlaylistUrl",
            "m3u8",
            "src",
            "data",
        ):
            found = _extract_url(value.get(key), depth + 1)
            if found:
                return found
    return None


_RATE_LIMIT_RE = re.compile(
    r"(?:\[HTTP\s*429\]|\bHTTP\s*429\b|\bstatus(?:Code)?\s*[:=]\s*429\b|"
    r"\bcode\s*[:=]\s*429\b|\b429\b|too\s+many\s+requests|rate[\s-]*limit|"
    r"请求过于频繁|请求太频繁|访问过于频繁|操作过于频繁|频率限制|触发频控|频控|限流)",
    re.IGNORECASE,
)
_RETRY_AFTER_RE = re.compile(
    r"(?:retryAfter\s*=\s*(\d{1,4})\s*s?|"
    r"(?:约|至少|等待|后|retry[^0-9]{0,12})\s*(\d{1,4})\s*(?:秒|s\b|sec)|"
    r"(\d{1,4})\s*秒后)",
    re.IGNORECASE,
)


def is_rate_limit_error(value: Any) -> bool:
    """Whether an LX script error/result indicates upstream rate limiting."""
    return bool(value) and bool(_RATE_LIMIT_RE.search(str(value)))


def _extract_retry_after(value: Any) -> float:
    """Parse a retry hint from an error message, bounded to 5-120 seconds."""
    match = _RETRY_AFTER_RE.search(str(value or ""))
    if match:
        raw = next((group for group in match.groups() if group), "")
        try:
            seconds = int(raw)
        except ValueError:
            seconds = 0
        if seconds > 0:
            return float(min(120, max(5, seconds + 1)))
    return 30.0


def _sanitize_headers(value: Any) -> dict[str, str]:
    """Keep bounded, header-safe playback headers returned by LX scripts."""
    if not isinstance(value, dict):
        return {}
    blocked = {
        "host",
        "content-length",
        "connection",
        "transfer-encoding",
        "proxy-authorization",
        "proxy-connection",
    }
    result: dict[str, str] = {}
    for key, item in value.items():
        if len(result) >= 32:
            break
        name = str(key or "").strip()
        text = str(item if item is not None else "").strip()
        if (
            not name
            or len(name) > 128
            or len(text) > 8192
            or name.lower() in blocked
            or "\r" in name
            or "\n" in name
            or "\r" in text
            or "\n" in text
        ):
            continue
        result[name] = text
    return result


class LxRuntimeRunner:
    """Invoke one LX source request in a permission-restricted Node process."""

    DEFAULT_TIMEOUT = 35.0
    MAX_SCRIPT_BYTES = 2 * 1024 * 1024
    MAX_RPC_REQUESTS = 96
    MAX_RPC_MESSAGE_BYTES = 2 * 1024 * 1024
    MAX_RPC_CONCURRENCY = 8

    def __init__(self, bridge_path: Path | None = None) -> None:
        self.bridge_path = bridge_path or Path(__file__).with_name("lx_runtime_bridge.js")
        self._warned_unavailable = False
        self._rate_limited_until: dict[str, float] = {}

    @property
    def node_path(self) -> str | None:
        """Locate Node at call time so a managed one-click install is picked up."""
        from .node_env import find_node

        return find_node()

    @property
    def available(self) -> bool:
        """Whether the host has Node.js and the bridge file is present."""
        return bool(self.node_path and self.bridge_path.is_file())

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
        result = await self.resolve_ex(
            script,
            source=source,
            music_info=music_info,
            quality=quality,
            request_handler=request_handler,
            timeout=timeout,
        )
        return str(result["url"]) if result else None

    async def resolve_ex(
        self,
        script: str,
        *,
        source: str,
        music_info: dict[str, Any],
        quality: str,
        request_handler: RequestHandler,
        timeout: float | None = None,
    ) -> dict[str, Any] | None:
        """Resolve a playback URL plus optional playback headers.

        Returns:
            ``{"url": ..., "headers": {...}}`` when a declared URL is produced,
            or None when unavailable, unsupported, failed or rate limited.
        """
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
        script_key = hashlib.sha1(script_bytes).hexdigest()[:16]
        now = time.monotonic()
        cooldown_until = self._rate_limited_until.get(script_key, 0.0)
        if cooldown_until > now:
            logger.debug(
                f"LX 运行时音源处于限流冷却期，跳过约 {int(cooldown_until - now) + 1} 秒"
            )
            return None
        if cooldown_until:
            self._rate_limited_until.pop(script_key, None)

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
        node_path = self.node_path
        if not node_path:
            return None
        try:
            process = await asyncio.create_subprocess_exec(
                node_path,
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
        saw_rate_limit = False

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
            nonlocal saw_rate_limit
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
                if isinstance(result, dict):
                    try:
                        if int(result.get("statusCode") or 0) == 429:
                            saw_rate_limit = True
                    except (TypeError, ValueError):
                        pass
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

        result_payload: dict[str, Any] | None = None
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
                    error_text = str(message.get("error") or "")
                    rate_limited = (
                        bool(message.get("rateLimited"))
                        or saw_rate_limit
                        or is_rate_limit_error(error_text)
                    )
                    if message.get("ok"):
                        url = _extract_url(message.get("url"))
                        init = message.get("init")
                        if (
                            url
                            and len(url) <= 2048
                            and is_public_http_url(url)
                            and _source_supports(init, str(source), str(quality))
                        ):
                            result_payload = {
                                "url": url,
                                "headers": _sanitize_headers(message.get("headers")),
                            }
                        elif url and not _source_supports(
                            init, str(source), str(quality)
                        ):
                            logger.debug(
                                f"LX 运行时脚本未声明 {source}/{quality}，拒绝采用返回结果"
                            )
                    elif error_text:
                        logger.debug(f"LX 运行时解析未成功：{error_text}")
                    if result_payload is None and rate_limited:
                        retry_seconds = _extract_retry_after(error_text)
                        self._rate_limited_until[script_key] = (
                            time.monotonic() + retry_seconds
                        )
                        if len(self._rate_limited_until) > 64:
                            cutoff = time.monotonic()
                            self._rate_limited_until = {
                                key: until
                                for key, until in self._rate_limited_until.items()
                                if until > cutoff
                            }
                        logger.info(
                            f"LX 运行时音源触发限流，冷却约 {int(retry_seconds)} 秒"
                        )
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
        return result_payload


__all__ = ["LxRuntimeRunner", "is_public_http_url", "is_rate_limit_error"]
