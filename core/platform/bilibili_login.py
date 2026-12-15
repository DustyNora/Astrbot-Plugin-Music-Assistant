from __future__ import annotations

import asyncio
import contextlib
import io
import time
from collections.abc import Awaitable, Callable
from typing import Any

import aiohttp
import qrcode
from yarl import URL

from astrbot.api import logger

from ..config import PluginConfig

# 需要保留的登录 Cookie；新版登录成功通过 Set-Cookie 下发这些字段。
_KEEP_COOKIES = (
    "SESSDATA",
    "bili_jct",
    "DedeUserID",
    "DedeUserID__ckMd5",
    "buvid3",
    "buvid4",
    "b_nut",
)


class BilibiliLogin:
    """Manage the single active Bilibili web QR login flow."""

    _USER_AGENT = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    )
    _REFERER = "https://www.bilibili.com/"
    _QR_GENERATE_URL = (
        "https://passport.bilibili.com/x/passport-login/web/qrcode/generate"
    )
    _QR_POLL_URL = "https://passport.bilibili.com/x/passport-login/web/qrcode/poll"

    def __init__(self, config: PluginConfig):
        self.config = config
        self._task: asyncio.Task | None = None
        self._session: aiohttp.ClientSession | None = None
        self._start_lock = asyncio.Lock()

    @staticmethod
    def _parse_cookie_pairs(raw: Any) -> dict[str, str]:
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
        data: dict[str, Any],
    ) -> dict[str, str]:
        """Merge login cookies from the jar, Set-Cookie and legacy callback URL."""
        found: dict[str, str] = {}
        for url in (cls._REFERER, "https://passport.bilibili.com/"):
            if session.cookie_jar is None:
                continue
            for name, morsel in session.cookie_jar.filter_cookies(URL(url)).items():
                if name in _KEEP_COOKIES and morsel.value:
                    found.setdefault(name, morsel.value)
        set_cookies = headers.getall("Set-Cookie", []) if headers else []
        for line in set_cookies:
            head = str(line).split(";", 1)[0]
            name, separator, value = head.partition("=")
            if separator and name.strip() in _KEEP_COOKIES and value.strip():
                found[name.strip()] = value.strip()
        # 旧版登录会把凭证拼在跨域回调 URL 的 query 中，作为兼容兜底。
        callback_url = str(data.get("url") or "")
        if "?" in callback_url:
            query = callback_url.split("?", 1)[1]
            for part in query.split("&"):
                name, separator, value = part.partition("=")
                if separator and name in _KEEP_COOKIES and value:
                    found.setdefault(name, value)
        return found

    def is_configured(self) -> bool:
        """Whether stored cookies contain a Bilibili login session."""
        cookies = self._parse_cookie_pairs(self.config.players.bilibili.cookies)
        return bool(cookies.get("SESSDATA"))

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
                "Origin": self._REFERER,
                "Accept": "application/json, text/plain, */*",
            },
        ) as response:
            if response.status >= 400:
                raise RuntimeError(f"哔哩哔哩登录接口返回 HTTP {response.status}")
            body = await response.json(content_type=None)
            headers = response.headers
        if not isinstance(body, dict):
            raise RuntimeError("哔哩哔哩登录接口返回了无效响应")
        return body, headers

    async def start(
        self,
        on_qr: Callable[[bytes], Awaitable[None]],
        on_message: Callable[[str], Awaitable[None]],
    ) -> None:
        """Request a QR code and start polling for Bilibili confirmation."""
        async with self._start_lock:
            if self._task and not self._task.done():
                await on_message("已有哔哩哔哩登录会话正在等待扫码")
                return

            session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20))
            self._session = session
            try:
                body, _ = await self._get_json(
                    session, self._QR_GENERATE_URL, {"source": "main-fe-header"}
                )
                data = body.get("data") if isinstance(body.get("data"), dict) else {}
                qr_url = str(data.get("url") or "")
                qrcode_key = str(data.get("qrcode_key") or "")
                if body.get("code") != 0 or not qr_url or not qrcode_key:
                    raise RuntimeError(
                        f"哔哩哔哩二维码接口未返回有效二维码（code={body.get('code')}）"
                    )
                qr = qrcode.make(qr_url)
                output = io.BytesIO()
                qr.save(output)
                await on_qr(output.getvalue())
                self._task = asyncio.create_task(
                    self._poll_login(on_message, session, qrcode_key)
                )
            except asyncio.CancelledError:
                await session.close()
                self._session = None
                raise
            except Exception as exc:
                await session.close()
                self._session = None
                logger.warning(f"[music] Could not start Bilibili QR login: {exc}")
                await on_message(f"无法开始哔哩哔哩登录：{exc}")

    async def _poll_login(
        self,
        on_message: Callable[[str], Awaitable[None]],
        session: aiohttp.ClientSession,
        qrcode_key: str,
    ) -> None:
        current_task = asyncio.current_task()
        expires_at = time.monotonic() + 180
        last_status: object = None
        try:
            while time.monotonic() < expires_at:
                body, headers = await self._get_json(
                    session,
                    self._QR_POLL_URL,
                    {"qrcode_key": qrcode_key, "source": "main-fe-header"},
                )
                data = body.get("data") if isinstance(body.get("data"), dict) else {}
                code = str(data.get("code") if data.get("code") is not None else "")
                if code != last_status:
                    status_messages = {
                        "86101": "等待扫描哔哩哔哩二维码",
                        "86090": "哔哩哔哩二维码已扫描，等待确认",
                        "86038": "哔哩哔哩二维码已失效",
                        "0": "哔哩哔哩扫码登录成功，正在保存登录状态",
                    }
                    if code in status_messages:
                        logger.info(status_messages[code])
                    last_status = code
                if code == "86038":
                    await on_message("哔哩哔哩二维码已过期，请重新登录")
                    return
                if code == "0":
                    cookies = self._collect_cookies(session, headers, data)
                    if not cookies.get("SESSDATA"):
                        raise RuntimeError("哔哩哔哩登录成功但未取得 SESSDATA")
                    cookie_string = "; ".join(
                        f"{name}={value}"
                        for name, value in cookies.items()
                        if value
                        and not any(char in f"{name}{value}" for char in ";\r\n")
                    )
                    self.config.players.bilibili.cookies = cookie_string
                    self.config.save_config()
                    uid = cookies.get("DedeUserID") or ""
                    suffix = f"UID：{uid}" if uid else ""
                    await on_message("哔哩哔哩登录成功，Cookie已写入配置。" + suffix)
                    return
                await asyncio.sleep(2)
            await on_message("哔哩哔哩登录二维码已超时，请重新登录")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(f"[music] Bilibili QR login failed: {exc}")
            with contextlib.suppress(Exception):
                await on_message(f"哔哩哔哩登录失败：{exc}")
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
