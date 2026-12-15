from __future__ import annotations

import asyncio
import contextlib
import io
import json
import time
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urlencode

import aiohttp
import qrcode
from yarl import URL

from astrbot.api import logger

from ..config import PluginConfig

# 扫码成功后保留的最小 Cookie 集合；os/appver 用于让服务端按 PC 端识别会员权益。
_KEEP_COOKIES = ("MUSIC_U", "__csrf")
_DEFAULT_COOKIES = {"os": "pc", "appver": "2.9.7"}

# 登录成功的 803 响应里，MUSIC_U 可能藏在任意层级的字符串字段中（cookie、
# data.cookie、JSON 字符串等）。用正则把它们一并捞出来做兜底。
import re as _re

_MUSIC_U_RE = _re.compile(r"MUSIC_U=([^;,\s\"']+)")
_CSRF_RE = _re.compile(r"__csrf=([^;,\s\"']+)")


class NetEaseLogin:
    """Manage the single active NetEase Cloud Music QR login flow."""

    _USER_AGENT = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    )
    _REFERER = "https://music.163.com/"
    _QR_KEY_URL = "https://music.163.com/api/login/qrcode/unikey"
    _QR_CHECK_URL = "https://music.163.com/api/login/qrcode/client/login"
    _QR_LOGIN_URL = "https://music.163.com/login?codekey="

    def __init__(self, config: PluginConfig):
        self.config = config
        self._task: asyncio.Task | None = None
        self._session: aiohttp.ClientSession | None = None
        self._start_lock = asyncio.Lock()

    @staticmethod
    def _parse_cookie_pairs(raw: Any) -> dict[str, str]:
        """Extract name/value cookie pairs from a raw Cookie header."""
        values: dict[str, str] = {}
        for item in str(raw or "").replace("\r", "").replace("\n", ";").split(";"):
            name, separator, value = item.strip().partition("=")
            if separator and name.strip():
                values[name.strip()] = value.strip()
        return values

    @classmethod
    def _collect_cookies(
        cls,
        session: aiohttp.ClientSession,
        headers: Any,
        body: dict[str, Any],
    ) -> dict[str, str]:
        """Merge cookies from the body, Set-Cookie headers, jar and any nested text."""
        found: dict[str, str] = {}

        def absorb(text: str) -> None:
            match = _MUSIC_U_RE.search(text)
            if match and match.group(1) and "MUSIC_U" not in found:
                found["MUSIC_U"] = match.group(1)
            csrf = _CSRF_RE.search(text)
            if csrf and csrf.group(1) and "__csrf" not in found:
                found["__csrf"] = csrf.group(1)

        def walk(value: Any, depth: int = 0) -> None:
            if depth > 6:
                return
            if isinstance(value, str):
                absorb(value)
            elif isinstance(value, dict):
                for item in value.values():
                    walk(item, depth + 1)
            elif isinstance(value, list):
                for item in value:
                    walk(item, depth + 1)

        walk(body)
        set_cookies = headers.getall("Set-Cookie", []) if headers else []
        for line in set_cookies:
            absorb(str(line))
            head = str(line).split(";", 1)[0]
            name, separator, value = head.partition("=")
            if separator and name.strip() in _KEEP_COOKIES and value.strip():
                found.setdefault(name.strip(), value.strip())
        if session.cookie_jar is not None:
            for name, morsel in session.cookie_jar.filter_cookies(
                URL(cls._REFERER)
            ).items():
                if name in _KEEP_COOKIES and morsel.value:
                    found.setdefault(name, morsel.value)
        return found

    def is_configured(self) -> bool:
        """Whether stored cookies contain a usable NetEase login token."""
        cookies = self._parse_cookie_pairs(self.config.players.netease.cookies)
        return bool(cookies.get("MUSIC_U"))

    async def _get_json(
        self,
        session: aiohttp.ClientSession,
        url: str,
        params: dict[str, Any],
    ) -> tuple[dict[str, Any], Any]:
        async with session.get(
            url,
            params=params,
            headers={
                "User-Agent": self._USER_AGENT,
                "Referer": self._REFERER,
                "Accept": "*/*",
            },
        ) as response:
            if response.status >= 400:
                raise RuntimeError(f"网易云登录接口返回 HTTP {response.status}")
            text = await response.text()
            headers = response.headers
        try:
            body = json.loads(text)
        except json.JSONDecodeError as exc:
            raise RuntimeError("网易云登录接口返回了无法解析的内容") from exc
        if not isinstance(body, dict):
            raise RuntimeError("网易云登录接口返回了无效响应")
        # 保留原始文本：部分服务端在成功时把凭证放在非标准字段里，
        # 轮询阶段可用正则兜底判定「已扫码确认」。
        body.setdefault("__raw_text", text)
        return body, headers

    async def start(
        self,
        on_qr: Callable[[bytes], Awaitable[None]],
        on_message: Callable[[str], Awaitable[None]],
    ) -> None:
        """Request a QR code and start polling for NetEase confirmation."""
        async with self._start_lock:
            if self._task and not self._task.done():
                await on_message("已有网易云音乐登录会话正在等待扫码")
                return

            session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20))
            self._session = session
            try:
                body, _ = await self._get_json(session, self._QR_KEY_URL, {"type": 1})
                unikey = str(body.get("unikey") or "")
                if not unikey:
                    raise RuntimeError(
                        f"网易云二维码接口未返回 unikey（code={body.get('code')}）"
                    )
                qr = qrcode.make(f"{self._QR_LOGIN_URL}{unikey}")
                output = io.BytesIO()
                qr.save(output)
                await on_qr(output.getvalue())
                self._task = asyncio.create_task(
                    self._poll_login(on_message, session, unikey)
                )
            except asyncio.CancelledError:
                await session.close()
                self._session = None
                raise
            except Exception as exc:
                await session.close()
                self._session = None
                logger.warning(f"[music] Could not start NetEase QR login: {exc}")
                await on_message(f"无法开始网易云音乐登录：{exc}")

    async def _poll_login(
        self,
        on_message: Callable[[str], Awaitable[None]],
        session: aiohttp.ClientSession,
        unikey: str,
    ) -> None:
        current_task = asyncio.current_task()
        expires_at = time.monotonic() + 180
        last_status: object = None
        try:
            while time.monotonic() < expires_at:
                body, headers = await self._get_json(
                    session,
                    self._QR_CHECK_URL,
                    {"type": 1, "key": unikey},
                )
                code = str(body.get("code") or "")
                if code != last_status:
                    status_messages = {
                        "800": "网易云音乐二维码已过期",
                        "801": "等待扫描网易云音乐二维码",
                        "802": "网易云音乐二维码已扫描，等待确认",
                        "803": "网易云音乐扫码登录成功，正在保存登录状态",
                    }
                    if code in status_messages:
                        logger.info(status_messages[code])
                    last_status = code
                if code == "800":
                    await on_message("网易云音乐二维码已过期，请重新登录")
                    return
                raw_text = str(body.get("__raw_text") or "")
                # 成功判定：标准 803，或响应里直接带出了 MUSIC_U（部分服务端
                # 用其它 code 但已下发凭证），两者都要当作扫码确认成功。
                confirmed = code == "803" or bool(_MUSIC_U_RE.search(raw_text))
                if confirmed:
                    cookies = self._collect_cookies(session, headers, body)
                    nickname = str(body.get("nickname") or "").strip()
                    if not cookies.get("MUSIC_U"):
                        # 扫码已确认但接口没给出凭证：明确告知用户，不再用笼统的
                        # 「登录失败」掩盖已扫码的事实，避免误判为没扫上。
                        logger.warning(
                            "[music] NetEase scan confirmed (803) but no MUSIC_U in response"
                        )
                        await on_message(
                            "网易云音乐已扫码确认，但接口未返回登录凭证，"
                            "请稍后重试；若反复失败，请手动复制 Cookie 填入配置。"
                        )
                        return
                    ordered: dict[str, str] = dict(_DEFAULT_COOKIES)
                    ordered.update(cookies)
                    cookie_string = "; ".join(
                        f"{name}={value}"
                        for name, value in ordered.items()
                        if value
                        and not any(char in f"{name}{value}" for char in ";\r\n")
                    )
                    self.config.players.netease.cookies = cookie_string
                    self.config.save_config()
                    suffix = f"昵称：{nickname}" if nickname else ""
                    # 成功消息含「成功」二字，start_login 会据此自动启用平台
                    # 并刷新凭据；务必保留该关键字。
                    await on_message(
                        "网易云音乐登录成功，Cookie已写入配置，已自动启用音源。" + suffix
                    )
                    return
                await asyncio.sleep(2)
            await on_message("网易云音乐登录二维码已超时，请重新登录")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(f"[music] NetEase QR login failed: {exc}")
            with contextlib.suppress(Exception):
                await on_message(f"网易云音乐登录失败：{exc}")
        finally:
            await session.close()
            if self._task is current_task:
                self._task = None
                self._session = None

    async def close(self) -> None:
        """Cancel the active login task and release its HTTP session."""
        async with self._start_lock:
            task = self._task
            if task and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            if self._session and not self._session.closed:
                await self._session.close()
            self._task = None
            self._session = None
