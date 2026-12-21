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
from dataclasses import dataclass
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


@dataclass(slots=True)
class _CallOutcome:
    """一次脚本调用的原始结果与异常标记。"""

    message: dict[str, Any] | None = None
    broken: bool = False
    timed_out: bool = False
    saw_rate_limit: bool = False
    protocol_error: str = ""


class _RuntimeWorker:
    """常驻 Node 沙箱：脚本只启动一次，之后多条解析共用同一进程。

    一个 worker 同一时间只服务一次解析（由所属 runner 的脚本锁保证），
    这样 ``lx.request`` 的回调只属于当前调用，不会在两个点歌请求间串线。
    """

    def __init__(
        self,
        runner: "LxRuntimeRunner",
        script_key: str,
        process: asyncio.subprocess.Process,
    ) -> None:
        self.runner = runner
        self.script_key = script_key
        self.process = process
        self.init: dict[str, Any] = {}
        self.calls = 0
        self.busy = False
        self.broken = False
        self.closed = False
        self.last_used = 0.0
        self.idle_handle: asyncio.TimerHandle | None = None
        self.write_lock = asyncio.Lock()
        loop = asyncio.get_running_loop()
        self.ready_future: asyncio.Future[dict[str, Any]] = loop.create_future()
        self.result_future: asyncio.Future[dict[str, Any]] | None = None
        self.read_task: asyncio.Task | None = None
        self.stderr_task: asyncio.Task | None = None
        self.request_handler: RequestHandler | None = None
        self.deadline = 0.0
        self.request_count = 0
        self.saw_rate_limit = False
        self.protocol_error = ""
        self.rpc_semaphore: asyncio.Semaphore | None = None
        self.call_tasks: set[asyncio.Task] = set()
        self.stderr_tail = bytearray()

    # ---------- I/O ----------

    async def _write(self, message: dict[str, Any]) -> None:
        line = json.dumps(
            message, ensure_ascii=False, separators=(",", ":"), default=str
        ).encode("utf-8") + b"\n"
        if len(line) > self.runner.MAX_RPC_MESSAGE_BYTES:
            raise ValueError("LX runtime message too large")
        stdin = self.process.stdin
        if stdin is None or stdin.is_closing():
            raise ConnectionError("LX runtime stdin closed")
        async with self.write_lock:
            stdin.write(line)
            await stdin.drain()

    async def _drain_stderr(self) -> None:
        stderr = self.process.stderr
        if stderr is None:
            return
        try:
            while True:
                chunk = await stderr.read(4096)
                if not chunk:
                    return
                self.stderr_tail.extend(chunk)
                if len(self.stderr_tail) > 8192:
                    del self.stderr_tail[:-8192]
        except asyncio.CancelledError:
            raise
        except (OSError, ValueError):
            return

    async def _read_loop(self) -> None:
        stdout = self.process.stdout
        if stdout is None:
            return
        try:
            while True:
                line = await stdout.readline()
                if not line:
                    break
                if len(line) > self.runner.MAX_RPC_MESSAGE_BYTES + 4096:
                    self.protocol_error = "LX 运行时返回数据超过大小限制"
                    break
                try:
                    message = json.loads(line.decode("utf-8", errors="replace"))
                except (ValueError, UnicodeDecodeError):
                    continue
                if not isinstance(message, dict):
                    continue
                kind = message.get("type")
                if kind == "ready":
                    init = message.get("init")
                    if not self.ready_future.done():
                        self.ready_future.set_result(
                            dict(init) if isinstance(init, dict) else {}
                        )
                    continue
                if kind == "boot_error":
                    error = str(message.get("error") or "LX runtime boot failed")
                    if not self.ready_future.done():
                        self.ready_future.set_exception(ValueError(error))
                    continue
                if kind == "request":
                    task = asyncio.create_task(self._service_request(message))
                    self.call_tasks.add(task)
                    task.add_done_callback(self.call_tasks.discard)
                    continue
                if kind == "result":
                    future = self.result_future
                    if future is not None and not future.done():
                        future.set_result(message)
                    continue
        except asyncio.CancelledError:
            raise
        except (OSError, ValueError) as exc:
            self.protocol_error = f"{type(exc).__name__}: {exc}"
        finally:
            self.broken = True
            if not self.ready_future.done():
                self.ready_future.set_exception(ConnectionError("LX runtime closed"))
            future = self.result_future
            if future is not None and not future.done():
                future.set_result({"ok": False, "error": "LX runtime closed", "__broken": True})

    async def _service_request(self, message: dict[str, Any]) -> None:
        request_id = message.get("id")
        try:
            url = str(message.get("url") or "")
            if not is_public_http_url(url):
                raise ValueError("请求地址无效或指向本机/内网")
            options = message.get("options")
            options = options if isinstance(options, dict) else {}
            self.request_count += 1
            if self.request_count > self.runner.MAX_RPC_REQUESTS:
                self.protocol_error = "LX 运行时 HTTP 请求次数超过限制"
                raise ValueError(self.protocol_error)
            loop = asyncio.get_running_loop()
            remaining = self.deadline - loop.time()
            if remaining <= 0:
                raise asyncio.TimeoutError
            handler = self.request_handler
            if handler is None:
                raise RuntimeError("LX 运行时没有活动的请求处理器")
            semaphore = self.rpc_semaphore
            if semaphore is None:
                raise RuntimeError("LX 运行时并发控制未就绪")
            async with semaphore:
                result = await asyncio.wait_for(
                    handler(url, options), timeout=min(18.0, remaining)
                )
            if isinstance(result, dict):
                try:
                    if int(result.get("statusCode") or 0) == 429:
                        self.saw_rate_limit = True
                except (TypeError, ValueError):
                    pass
            await self._write(
                {"type": "response", "id": request_id, "response": result}
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - pass request errors to LX callback
            try:
                await self._write(
                    {
                        "type": "response",
                        "id": request_id,
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )
            except (BrokenPipeError, ConnectionError, OSError, ValueError):
                pass

    async def _cancel_call_tasks(self) -> None:
        tasks = [task for task in self.call_tasks if not task.done()]
        self.call_tasks.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    # ---------- 生命周期 ----------

    async def boot(self, script: str, timeout: float) -> None:
        """启动脚本并等待其声明 sources；失败抛异常由上层回收进程。"""
        await self._write({"type": "boot", "script": script})
        init = await asyncio.wait_for(self.ready_future, timeout=timeout)
        self.init = dict(init) if isinstance(init, dict) else {}

    async def call(
        self,
        *,
        source: str,
        quality: str,
        music_info: dict[str, Any],
        request_handler: RequestHandler,
        timeout: float,
    ) -> _CallOutcome:
        """在常驻进程里执行一次 musicUrl 解析。"""
        loop = asyncio.get_running_loop()
        self.busy = True
        self.calls += 1
        self.request_handler = request_handler
        self.deadline = loop.time() + timeout
        self.request_count = 0
        self.saw_rate_limit = False
        self.protocol_error = ""
        self.rpc_semaphore = asyncio.Semaphore(self.runner.MAX_RPC_CONCURRENCY)
        self.result_future = loop.create_future()
        outcome = _CallOutcome()
        try:
            await self._write(
                {
                    "type": "call",
                    "id": 1,
                    "source": str(source),
                    "quality": str(quality),
                    "musicInfo": music_info,
                }
            )
            remaining = max(0.001, self.deadline - loop.time())
            message = await asyncio.wait_for(
                asyncio.shield(self.result_future), timeout=remaining
            )
            outcome.message = message if isinstance(message, dict) else None
            outcome.saw_rate_limit = self.saw_rate_limit
            outcome.protocol_error = self.protocol_error
            if isinstance(outcome.message, dict) and outcome.message.get("__broken"):
                outcome.broken = True
        except asyncio.TimeoutError:
            outcome.timed_out = True
            outcome.broken = True
            logger.debug("LX 运行时解析超时")
        except asyncio.CancelledError:
            self.broken = True
            self.busy = False
            self.result_future = None
            await self._cancel_call_tasks()
            await self.close()
            raise
        except (BrokenPipeError, ConnectionError, OSError, ValueError) as exc:
            outcome.broken = True
            outcome.protocol_error = f"{type(exc).__name__}: {exc}"
            logger.debug(f"LX 运行时通信失败：{type(exc).__name__}: {exc}")
        self.result_future = None
        self.busy = False
        await self._cancel_call_tasks()
        if outcome.broken:
            self.broken = True
            await self.close()
        return outcome

    def kill_sync(self) -> None:
        """不等待地终止进程，用于事件循环结束前的兜底清理。"""
        self.broken = True
        self.closed = True
        if self.idle_handle is not None:
            self.idle_handle.cancel()
            self.idle_handle = None
        process = self.process
        if process.returncode is None:
            try:
                process.kill()
            except (ProcessLookupError, OSError):
                pass

    async def close(self) -> None:
        """终止进程并等待其退出，避免留下孤儿 Node 进程。"""
        self.broken = True
        self.busy = False
        if self.idle_handle is not None:
            self.idle_handle.cancel()
            self.idle_handle = None
        if self.closed:
            return
        self.closed = True
        process = self.process
        if process.returncode is None:
            try:
                process.kill()
            except (ProcessLookupError, OSError):
                pass
        await self._cancel_call_tasks()
        tasks = [
            task
            for task in (self.read_task, self.stderr_task)
            if task is not None and not task.done()
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if process.returncode is None:
            try:
                await asyncio.wait_for(process.wait(), timeout=1.0)
            except (asyncio.TimeoutError, ProcessLookupError):
                pass
        if self.stderr_tail:
            text = self.stderr_tail.decode("utf-8", errors="replace").strip()
            if text:
                logger.debug(f"LX 运行时日志：{text[-1000:]}")
            self.stderr_tail.clear()


class LxRuntimeRunner:
    """Invoke LX source requests in a permission-restricted Node sandbox.

    每个脚本只启动一次 Node 进程并保留其 VM 上下文，后续同脚本的解析
    直接复用（参考常驻沙箱模型）；闲置超时或累计调用达上限后自动回收。
    同一脚本的并发解析超出常驻 worker 时使用一次性临时进程，互不阻塞。
    """

    DEFAULT_TIMEOUT = 35.0
    MAX_SCRIPT_BYTES = 2 * 1024 * 1024
    MAX_RPC_REQUESTS = 96
    MAX_RPC_MESSAGE_BYTES = 2 * 1024 * 1024
    MAX_RPC_CONCURRENCY = 8
    IDLE_TTL_SECONDS = 600.0
    MAX_CALLS_PER_WORKER = 200
    BOOT_TIMEOUT = 8.0

    def __init__(self, bridge_path: Path | None = None) -> None:
        self.bridge_path = bridge_path or Path(__file__).with_name("lx_runtime_bridge.js")
        self._warned_unavailable = False
        self._rate_limited_until: dict[str, float] = {}
        self._workers: dict[str, _RuntimeWorker] = {}
        self._key_locks: dict[str, asyncio.Lock] = {}
        self._spawn_count = 0

    @property
    def node_path(self) -> str | None:
        """Locate Node at call time so a managed one-click install is picked up."""
        from .node_env import find_node

        return find_node()

    @property
    def available(self) -> bool:
        """Whether the host has Node.js and the bridge file is present."""
        return bool(self.node_path and self.bridge_path.is_file())

    @property
    def cached_worker_count(self) -> int:
        """当前常驻缓存的沙箱数量（测试与诊断用）。"""
        return len(self._workers)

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
            ).encode("utf-8")
        except (TypeError, ValueError):
            logger.warning("LX 运行时请求参数无法序列化")
            return None
        if len(payload) > self.MAX_RPC_MESSAGE_BYTES:
            logger.warning("LX 运行时请求参数超过大小限制")
            return None
        del payload  # 协议按字段分条发送，不再整包写入

        timeout_s = float(timeout or self.DEFAULT_TIMEOUT)
        loop = asyncio.get_running_loop()
        lock = self._key_locks.get(script_key)
        if lock is None:
            lock = asyncio.Lock()
            self._key_locks[script_key] = lock

        if lock.locked():
            # 同一脚本已有解析在跑：用临时沙箱并发处理，结束即回收。
            worker = await self._spawn_worker(script_key, script, min(timeout_s, self.BOOT_TIMEOUT))
            if worker is None:
                return None
            try:
                outcome = await worker.call(
                    source=source,
                    quality=quality,
                    music_info=music_info,
                    request_handler=request_handler,
                    timeout=timeout_s,
                )
                return self._finalize_result(script_key, worker, outcome, source, quality)
            finally:
                await worker.close()

        await lock.acquire()
        worker: _RuntimeWorker | None = None
        try:
            worker = self._workers.get(script_key)
            now_mono = loop.time()
            if worker is not None and (
                worker.broken
                or worker.closed
                or worker.calls >= self.MAX_CALLS_PER_WORKER
                or now_mono - worker.last_used > self.IDLE_TTL_SECONDS
            ):
                self._workers.pop(script_key, None)
                await worker.close()
                worker = None
            if worker is None:
                worker = await self._spawn_worker(
                    script_key, script, min(timeout_s, self.BOOT_TIMEOUT)
                )
                if worker is None:
                    return None
                self._workers[script_key] = worker
            if worker.idle_handle is not None:
                worker.idle_handle.cancel()
                worker.idle_handle = None
            try:
                outcome = await worker.call(
                    source=source,
                    quality=quality,
                    music_info=music_info,
                    request_handler=request_handler,
                    timeout=timeout_s,
                )
            except asyncio.CancelledError:
                self._workers.pop(script_key, None)
                await worker.close()
                raise
            except Exception as exc:  # noqa: BLE001 - 异常沙箱直接丢弃重建
                logger.debug(f"LX 运行时调用异常：{type(exc).__name__}: {exc}")
                self._workers.pop(script_key, None)
                await worker.close()
                return None
            result = self._finalize_result(script_key, worker, outcome, source, quality)
            if (
                outcome.broken
                or worker.broken
                or worker.closed
                or worker.calls >= self.MAX_CALLS_PER_WORKER
            ):
                self._workers.pop(script_key, None)
                await worker.close()
            else:
                worker.last_used = loop.time()
                self._arm_idle_reaper(script_key, worker)
            return result
        finally:
            lock.release()

    # ---------- worker 管理 ----------

    async def _spawn_worker(
        self, script_key: str, script: str, timeout: float
    ) -> _RuntimeWorker | None:
        if not self.available:
            return None
        node_path = self.node_path
        if not node_path:
            return None
        env = {
            key: value
            for key, value in os.environ.items()
            if key.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP"}
        }
        bridge = str(self.bridge_path.resolve())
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
        self._spawn_count += 1
        worker = _RuntimeWorker(self, script_key, process)
        worker.read_task = asyncio.create_task(worker._read_loop())
        worker.stderr_task = asyncio.create_task(worker._drain_stderr())
        try:
            await worker.boot(script, timeout)
        except asyncio.CancelledError:
            await worker.close()
            raise
        except Exception as exc:  # noqa: BLE001 - 脚本启动失败按不可用处理
            logger.warning(
                f"LX 运行时脚本启动失败：{type(exc).__name__}: {exc}"
            )
            await worker.close()
            return None
        return worker

    def _arm_idle_reaper(self, script_key: str, worker: _RuntimeWorker) -> None:
        loop = asyncio.get_running_loop()

        def _reap() -> None:
            worker.idle_handle = None
            if self._workers.get(script_key) is not worker or worker.busy:
                return
            if loop.time() - worker.last_used < self.IDLE_TTL_SECONDS:
                return
            self._workers.pop(script_key, None)
            worker.kill_sync()

        worker.idle_handle = loop.call_later(self.IDLE_TTL_SECONDS, _reap)

    def _finalize_result(
        self,
        script_key: str,
        worker: _RuntimeWorker,
        outcome: _CallOutcome,
        source: str,
        quality: str,
    ) -> dict[str, Any] | None:
        if outcome.broken:
            if outcome.protocol_error:
                logger.debug(f"LX 运行时解析失败：{outcome.protocol_error}")
            return None
        message = outcome.message
        error_text = ""
        rate_limited = outcome.saw_rate_limit
        payload: dict[str, Any] | None = None
        if message is not None:
            error_text = str(message.get("error") or "")
            rate_limited = (
                rate_limited
                or bool(message.get("rateLimited"))
                or is_rate_limit_error(error_text)
            )
            init = message.get("init")
            if isinstance(init, dict) and init:
                worker.init = init
            if message.get("ok"):
                url = _extract_url(message.get("url"))
                if (
                    url
                    and len(url) <= 2048
                    and is_public_http_url(url)
                    and _source_supports(worker.init, str(source), str(quality))
                ):
                    payload = {
                        "url": url,
                        "headers": _sanitize_headers(message.get("headers")),
                    }
                elif url and not _source_supports(
                    worker.init, str(source), str(quality)
                ):
                    logger.debug(
                        f"LX 运行时脚本未声明 {source}/{quality}，拒绝采用返回结果"
                    )
            elif error_text:
                logger.debug(f"LX 运行时解析未成功：{error_text}")
        if outcome.protocol_error and payload is not None:
            payload = None
        if payload is None and rate_limited:
            retry_seconds = _extract_retry_after(error_text)
            self._rate_limited_until[script_key] = time.monotonic() + retry_seconds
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
        return payload

    async def close(self) -> None:
        """Close all cached runtime sandboxes."""
        workers = list(self._workers.values())
        self._workers.clear()
        for worker in workers:
            try:
                await worker.close()
            except Exception as exc:  # noqa: BLE001 - 清理失败不影响退出
                logger.debug(f"LX 运行时关闭失败：{exc}")

    def __del__(self) -> None:  # pragma: no cover - 解释器退出兜底
        for worker in list(getattr(self, "_workers", {}).values()):
            try:
                worker.kill_sync()
            except Exception:
                pass


__all__ = ["LxRuntimeRunner", "is_public_http_url", "is_rate_limit_error"]
