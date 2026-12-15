from __future__ import annotations

import asyncio
import contextlib
import hashlib
import io
import json
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import quote, urlencode

import aiohttp
import qrcode

from astrbot.api import logger

from ..config import PluginConfig


class _KuwoApiError(RuntimeError):
    """Kuwo desktop API rejected the request with a business code."""

    def __init__(self, message: str, code: Any = None):
        super().__init__(message)
        self.upstream_code = code


class KuwoLogin:
    """Manage the single active Kuwo desktop-protocol QR login flow."""

    _API_ORIGIN = "https://bd-api.kuwo.cn"
    _QR_KEY_PATH = "/api/ucenter/login/qrCode"
    _QR_STATUS_PATH = "/api/ucenter/login/qrCodeStatus"
    _LOGIN_PATH = "/api/ucenter/users/login"
    _QR_PAGE_BASE = "https://bodian-oia.kuwo.cn/bodian/download.html"
    _USER_AGENT = "Dart/3.3 (dart:io)"

    def __init__(self, config: PluginConfig):
        self.config = config
        self._task: asyncio.Task | None = None
        self._session: aiohttp.ClientSession | None = None
        self._start_lock = asyncio.Lock()
        self._device_id = uuid.uuid4().hex[:16]

    @staticmethod
    def _parse_cookie_pairs(raw: Any) -> dict[str, str]:
        values: dict[str, str] = {}
        for item in str(raw or "").replace("\r", "").replace("\n", ";").split(";"):
            name, separator, value = item.strip().partition("=")
            if separator and name.strip():
                values[name.strip()] = value.strip()
        return values

    @staticmethod
    def _sign(path: str, params: dict[str, Any], body: str = "") -> str:
        """Sign desktop query parameters the same way as the official client."""
        query = urlencode({key: value for key, value in params.items() if value is not None})
        filtered = "".join(
            sorted(
                char
                for char in query
                if char.isascii() and char.isalnum()
            )
        )
        seed = f"kuwotest{filtered}"
        if body:
            seed += hashlib.md5(f"{body}kuwotest".encode()).hexdigest()
        return hashlib.md5(f"{seed}{path}".encode()).hexdigest()

    def _headers(self) -> dict[str, str]:
        return {
            "User-Agent": self._USER_AGENT,
            "plat": "win",
            "channel": "W1",
            "ver": "1.1.7",
            "svrver": "13",
            "api-ver": "application/json",
            "brand": "Windows",
            "net": "wifi",
            "devid": self._device_id,
            "qimei36": self._device_id,
            "Content-Type": "application/json",
            "Accept-Encoding": "gzip",
        }

    async def _call(
        self,
        session: aiohttp.ClientSession,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        method: str = "GET",
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        query: dict[str, Any] = dict(params or {})
        query.setdefault("uid", "-1")
        query.setdefault("token", "")
        body_text = (
            json.dumps(body, ensure_ascii=False, separators=(",", ":"))
            if body is not None
            else ""
        )
        query["timestamp"] = str(int(time.time() * 1000))
        query["sign"] = self._sign(path, query, body_text)
        url = f"{self._API_ORIGIN}{path}?{urlencode(query)}"
        headers = self._headers()
        try:
            request = (
                session.post(url, data=body_text.encode("utf-8"), headers=headers)
                if method.upper() == "POST"
                else session.get(url, headers=headers)
            )
            async with request as response:
                if response.status >= 400:
                    raise _KuwoApiError(
                        f"酷我登录接口返回 HTTP {response.status}", response.status
                    )
                text = await response.text()
            payload = json.loads(text)
        except _KuwoApiError:
            raise
        except json.JSONDecodeError as exc:
            raise RuntimeError("酷我登录接口返回了无法解析的内容") from exc
        if not isinstance(payload, dict):
            raise RuntimeError("酷我登录接口返回了无效响应")
        code = payload.get("code")
        if str(code) != "200":
            message = str(payload.get("msg") or payload.get("message") or "")
            raise _KuwoApiError(
                f"酷我登录接口返回错误（code={code} {message}）".strip(), code
            )
        return payload

    def is_configured(self) -> bool:
        """Whether stored cookies contain Kuwo token and account id."""
        cookies = self._parse_cookie_pairs(self.config.players.kuwo.cookies)
        return bool(cookies.get("token") and (cookies.get("userid") or cookies.get("uid")))

    async def start(
        self,
        on_qr: Callable[[bytes], Awaitable[None]],
        on_message: Callable[[str], Awaitable[None]],
    ) -> None:
        """Request a QR code and start polling for Kuwo confirmation."""
        async with self._start_lock:
            if self._task and not self._task.done():
                await on_message("已有酷我音乐登录会话正在等待扫码")
                return

            session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20))
            self._session = session
            try:
                payload = await self._call(session, self._QR_KEY_PATH)
                data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
                qr_key = str(data.get("qrCode") or "")
                if not qr_key:
                    raise RuntimeError("酷我二维码接口未返回 qrCode")
                qr_url = (
                    f"{self._QR_PAGE_BASE}?pageName=login_pc&pt=3"
                    f"&id={quote(qr_key, safe='')}"
                )
                qr = qrcode.make(qr_url)
                output = io.BytesIO()
                qr.save(output)
                await on_qr(output.getvalue())
                self._task = asyncio.create_task(
                    self._poll_login(on_message, session, qr_key)
                )
            except asyncio.CancelledError:
                await session.close()
                self._session = None
                raise
            except Exception as exc:
                await session.close()
                self._session = None
                logger.warning(f"[music] Could not start Kuwo QR login: {exc}")
                await on_message(f"无法开始酷我音乐登录：{exc}")

    async def _exchange_login(
        self, session: aiohttp.ClientSession, qr_key: str
    ) -> dict[str, Any] | None:
        """Exchange a confirmed QR key for uid/token; None when not yet confirmed."""
        try:
            payload = await self._call(
                session,
                self._LOGIN_PATH,
                method="POST",
                body={"authType": 10, "qrCode": qr_key},
            )
        except _KuwoApiError as exc:
            if str(exc.upstream_code) == "11027":
                return None
            raise
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        token = str(data.get("token") or "").strip()
        user = data.get("userInfo") or data.get("user") or {}
        if not isinstance(user, dict):
            user = {}
        uid = next(
            (
                str(value).strip()
                for value in (data.get("id"), data.get("uid"), user.get("id"), user.get("uid"))
                if value not in (None, "")
            ),
            "",
        )
        if not token or not uid:
            raise RuntimeError("酷我登录成功但响应缺少 token 或用户 ID")
        return {"token": token, "uid": uid}

    async def _poll_login(
        self,
        on_message: Callable[[str], Awaitable[None]],
        session: aiohttp.ClientSession,
        qr_key: str,
    ) -> None:
        current_task = asyncio.current_task()
        expires_at = time.monotonic() + 180
        last_status: object = None
        try:
            while time.monotonic() < expires_at:
                payload = await self._call(
                    session, self._QR_STATUS_PATH, params={"qrCode": qr_key}
                )
                data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
                status = str(data.get("status") if data.get("status") is not None else "")
                if status != last_status:
                    status_messages = {
                        "1": "等待扫描酷我二维码",
                        "2": "酷我二维码已过期",
                        "3": "酷我扫码登录成功，正在保存登录状态",
                    }
                    if status in status_messages:
                        logger.info(status_messages[status])
                    last_status = status
                if status == "2":
                    await on_message("酷我二维码已过期，请重新登录")
                    return
                if status == "3":
                    result = await self._exchange_login(session, qr_key)
                    if result is None:
                        await asyncio.sleep(2)
                        continue
                    token = result["token"]
                    uid = result["uid"]
                    if any(
                        char in f"{token}{uid}" for char in ";\r\n"
                    ):
                        raise RuntimeError("酷我登录返回了不安全的凭据字段")
                    cookie_string = f"token={token}; userid={uid}"
                    self.config.players.kuwo.cookies = cookie_string
                    self.config.save_config()
                    await on_message(f"酷我音乐登录成功，Cookie已写入配置。ID：{uid}")
                    return
                await asyncio.sleep(2)
            await on_message("酷我登录二维码已超时，请重新登录")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(f"[music] Kuwo QR login failed: {exc}")
            with contextlib.suppress(Exception):
                await on_message(f"酷我音乐登录失败：{exc}")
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
