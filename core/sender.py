import asyncio
import base64
import json
import random
import re
import time
import uuid
import weakref
from collections.abc import Iterator
from io import BytesIO
from pathlib import Path
from typing import Any

import botpy.message
from botpy.http import Route
from PIL import Image as PILImage

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent
from astrbot.core.message.components import (
    ActionRow,
    Button,
    File,
    Image,
    Plain,
    Record,
)
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)
from astrbot.core.platform.sources.qqofficial.qqofficial_message_event import (
    QQOfficialMessageEvent,
)

from .ark_card import ArkCard
from .audio_tools import (
    AMR_ENCODER,
    prepare_voice,
    probe_duration,
    sniff_audio_format,
    supports_encoder,
)
from .config import PluginConfig
from .lyrics_renderer import LyricsRenderer
from .model import Song
from .music_service import MusicService
from .platform import BaseMusicPlayer
from .song_renderer import CardRenderer
from .utils import song_platform_label
from .voice_format import VoiceFormatMemory

UNICODE_ESCAPE_PATTERN = re.compile(r"\\u([0-9a-fA-F]{4})")
COMMENT_NOISE_PATTERN = re.compile(r"[\x00-\x08\x0b-\x1f\x7f\ue000-\uf8ff]")
COMMENT_EMOJI_PATTERN = re.compile(r"\[[a-zA-Z]+\]e\d+\[/[a-zA-Z]+\]|(?:e\d{6})+")

SELECT_PAGE_SIZE = 10  # 每页候选歌曲数（对应 1~10 编号按钮），超出用翻页按钮浏览
_COVER_CONCURRENCY = 5

# 文本/图片选歌模式的翻页指令 → 页码增量
_PAGE_COMMANDS = {
    "下一页": 1,
    "下页": 1,
    "后一页": 1,
    "next": 1,
    "n": 1,
    "+": 1,
    "上一页": -1,
    "上页": -1,
    "前一页": -1,
    "prev": -1,
    "p": -1,
    "-": -1,
}


def parse_page_command(text: str) -> int | None:
    """解析翻页文字指令，返回页码增量；非翻页指令返回 None。"""
    return _PAGE_COMMANDS.get(str(text or "").strip().lower())

# 语音条可用格式，同时也是自动模式的尝试顺序：
# MP3 兼容性最好，失败再退回 QQ 原生更省的 AMR
VOICE_FORMAT_CHOICES: tuple[str, ...] = ("mp3", "amr")

# 5 分钟时长上限只存在于 QQ 官方富媒体接口（silk 软限制 20 MB 同理）。
# OneBot（NapCat/Lagrange 等协议端）、微信等平台由协议端自行转码，没有这个
# 约束，不能对它们套用同一上限，否则会把本来能发的长语音误判成文件。
QQ_OFFICIAL_PLATFORMS: frozenset[str] = frozenset({
    "qq_official",
    "qq_official_webhook",
    "qq_official_v2",
})
# 能渲染 Markdown 文本的平台，与是否支持按钮无关；
# 其余平台会按纯文本发送，选中文字里的 `**` 等标记会原样显示。
MARKDOWN_PLATFORMS: frozenset[str] = QQ_OFFICIAL_PLATFORMS | frozenset({
    "telegram",
    "lark",
    "dingtalk",
    "kook",
    "discord",
    "mattermost",
    "slack",
    "webchat",
})
VOICE_DURATION_LIMIT_SEC = 300
"""QQ 官方语音条时长上限（秒）：超过则预检直接跳过语音，避免反复重试白等。"""

VOICE_HINTS: dict[str, int] = {
    "qq_official": VOICE_DURATION_LIMIT_SEC,
    "qq_official_webhook": VOICE_DURATION_LIMIT_SEC,
    "qq_official_v2": VOICE_DURATION_LIMIT_SEC,
    "wecom": 60,
    "wecom_ai_bot": 60,
}

# 适配器把 Record 静默丢弃后按空 markdown 发送时，QQ 返回的特征错误。
# 出现该错误说明语音根本没发出去（多为适配器转 silk 失败：缺 pilk/ffmpeg），
# 换格式或直发链接都不会有用——它们走的也是同一条适配器转码路径。
_VOICE_DROP_MARKERS: tuple[str, ...] = (
    "无效 markdown content",
    "invalid markdown content",
)


def _voice_dropped_by_adapter(detail: str) -> bool:
    """识别「语音被适配器丢弃、按空 markdown 发送」的特征错误。"""
    lowered = (detail or "").lower()
    return any(marker in lowered for marker in _VOICE_DROP_MARKERS)


# QQ 官方富媒体接口对语音（silk）的限制为软限制 20 MB / 硬限制 200 MB（官方
# 文档只写了大小）。长歌或高音质大文件容易超限，实测服务端还会报「上传音频
# 时长超过限制」这类未标注的校验错误。识别到后不再重试其余格式或直发链接
# ——同一首歌再传几次结果一样，只会白上传大文件浪费时间。
_VOICE_LIMIT_MARKERS: tuple[str, ...] = (
    "时长超过限制",
    "时长超限",
    "duration exceed",
    "duration limit",
)


def _voice_duration_rejected(detail: str) -> bool:
    """识别服务端「语音时长超过限制」的特征错误。"""
    lowered = (detail or "").lower()
    return any(marker in lowered for marker in _VOICE_LIMIT_MARKERS)


def _voice_duration_over_limit(duration_ms: int | None, max_seconds: int = 0) -> bool:
    """判断歌曲时长是否超过语音条上限（默认 5 分钟）。

    超过上限时发送必定被服务端拒绝，且适配器会对每次尝试退避重试 5 次
    （2+4+8+16 秒），因此应在发送前预检跳过，而不是等失败再止损。

    Args:
        duration_ms: 歌曲时长（毫秒），未知（None/0）时不拦截。
        max_seconds: 用户配置的截断时长；大于 0 时按截断后的时长判断，
            这样「截到 3 分钟再发」的长歌仍可走语音条。
    """
    if not duration_ms or duration_ms <= 0:
        return False
    effective = duration_ms / 1000
    if max_seconds and max_seconds > 0:
        effective = min(effective, max_seconds)
    return effective > VOICE_DURATION_LIMIT_SEC


def _voice_bitrate_for_size(size_bytes: int) -> str:
    """按源文件体积选择语音条 MP3 码率。

    QQ 官方富媒体语音（silk）软限制 20 MB，源文件越大转出的 silk 越容易
    超限被拒。转码时按体积分档降码率，在不明显损失可听性的前提下把语音条
    压进限制；小文件仍用 128k 保音质。仅用于 MP3，AMR/Opus 走各自固定码率。
    """
    if size_bytes > 16 * 1024 * 1024:
        return "64k"
    if size_bytes > 8 * 1024 * 1024:
        return "96k"
    return "128k"


def _cfg_value(node: Any, name: str, default: Any) -> Any:
    """读取配置项，缺失或为 None 时返回默认值。"""
    try:
        value = getattr(node, name)
    except AttributeError:
        return default
    return default if value is None else value


def clean_comment_text(content: str) -> str:
    """还原转义序列并清理评论里的控制符与私用区字符。"""
    content = UNICODE_ESCAPE_PATTERN.sub(lambda m: chr(int(m.group(1), 16)), content)
    # 合并代理对，丢弃孤立代理项，避免残留半截字符
    content = content.encode("utf-16", "surrogatepass").decode("utf-16", "ignore")
    content = COMMENT_NOISE_PATTERN.sub("", content)
    content = COMMENT_EMOJI_PATTERN.sub("", content)
    return re.sub(r"\[[^\]]*]", "", content).replace("\\n", "\n").strip()


class MusicSender:
    def __init__(
        self,
        config: PluginConfig,
        lyrics_renderer: LyricsRenderer,
        song_renderer: CardRenderer,
        music_service: MusicService,
    ):
        """Create message presentation using the plugin's shared music service.

        Args:
            config: Plugin configuration.
            lyrics_renderer: Renderer for lyric images.
            song_renderer: Renderer for candidate menus.
            music_service: Service owned and managed by the plugin lifecycle.
        """
        self.cfg = config
        self.lyrics_renderer = lyrics_renderer
        self.song_renderer = song_renderer
        self.music_service = music_service
        self.ark_card = ArkCard(config)
        self._cover_request_slots = asyncio.Semaphore(_COVER_CONCURRENCY)
        self._selection_message_ids: dict[str, str | int] = {}
        self._selection_contexts: dict[str, dict[str, Any]] = {}
        self._selection_active: dict[str, str] = {}
        # 每个发送者一把互斥锁；用弱引用字典，发送者不再点歌后锁自动回收，
        # 长期运行不会因为曾经出现过的用户数增长而无限占内存。
        self._selection_locks: "weakref.WeakValueDictionary[str, asyncio.Lock]" = (
            weakref.WeakValueDictionary()
        )
        self._selection_timers: dict[str, asyncio.Task[None]] = {}
        self.voice_memory = VoiceFormatMemory(
            config.data_dir / "voice_formats.json", VOICE_FORMAT_CHOICES
        )
        # 本次发送链路中语音是否已被服务端以「时长超过限制」拒绝；
        # 命中后同一首歌不再尝试其余语音方式，直接走文件发送。
        self._voice_limit_hit = False

    async def close(self) -> None:
        """Release resources owned by the sender."""
        timers = list(self._selection_timers.values())
        self._selection_timers.clear()
        for timer in timers:
            timer.cancel()
        if timers:
            await asyncio.gather(*timers, return_exceptions=True)
        self._selection_contexts.clear()
        self._selection_active.clear()
        await self.ark_card.close()

    async def _recall_qqofficial_message(
        self, event: QQOfficialMessageEvent, message_id: str
    ) -> None:
        source = event.message_obj.raw_message
        route_path = None
        route_params = {}

        if isinstance(source, botpy.message.GroupMessage):
            route_path = "/v2/groups/{group_openid}/messages/{message_id}"
            route_params["group_openid"] = source.group_openid
        elif isinstance(source, botpy.message.C2CMessage):
            route_path = "/v2/users/{openid}/messages/{message_id}"
            route_params["openid"] = source.author.user_openid
        elif isinstance(source, botpy.message.DirectMessage):
            route_path = "/dms/{guild_id}/messages/{message_id}"
            route_params["guild_id"] = source.guild_id
        elif isinstance(source, botpy.message.Message):
            await event.bot.api.recall_message(
                channel_id=source.channel_id,
                message_id=message_id,
            )
            return

        if route_path:
            await event.bot.api._http.request(
                Route(
                    "DELETE",
                    route_path,
                    message_id=message_id,
                    **route_params,
                )
            )

    @staticmethod
    def selection_key(event: AstrMessageEvent) -> str:
        return f"{event.unified_msg_origin}:{event.get_sender_id()}"

    def _get_selection_lock(self, key: str) -> asyncio.Lock:
        """Return the per-sender lock that serializes candidate menus."""
        lock = self._selection_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._selection_locks[key] = lock
        return lock

    async def _expire_selection(
        self, event: AstrMessageEvent, selection_id: str
    ) -> None:
        """Drop a selection when its click window ends, unless it is being handled."""
        await asyncio.sleep(self.cfg.search_config.timeout)
        self._selection_timers.pop(selection_id, None)
        context = self._selection_contexts.get(selection_id)
        if context is not None and not context["handled"]:
            self._clear_selection(event, selection_id)

    def begin_selection(self, event: AstrMessageEvent) -> str:
        """Reserve the current selection ID as soon as a valid request arrives.

        Args:
            event: The new song request.

        Returns:
            The ID used to track the search and any resulting menu.
        """
        self.cancel_pending_selection(event)
        selection_id = uuid.uuid4().hex
        self._selection_active[self.selection_key(event)] = selection_id
        return selection_id

    def is_current_selection(self, event: AstrMessageEvent, selection_id: str) -> bool:
        return self._selection_active.get(self.selection_key(event)) == selection_id

    def cancel_pending_selection(
        self, event: AstrMessageEvent, selection_id: str | None = None
    ) -> None:
        """Release a request that is searching or waiting for a choice.

        Args:
            event: The request's conversation and sender.
            selection_id: The specific request to release, or the current request.
        """
        if selection_id is None:
            selection_id = self._selection_active.get(self.selection_key(event))
        if selection_id is not None and not self._selection_contexts.get(
            selection_id, {}
        ).get("handled"):
            self._clear_selection(event, selection_id)

    def _register_selection(
        self,
        event: AstrMessageEvent,
        songs: list[Song],
        player: BaseMusicPlayer,
        selection_id: str,
    ) -> None:
        """Store the candidates for the current request.

        Args:
            event: The event that requested the menu.
            songs: Candidate songs in display order.
            player: The music player that found the songs.
            selection_id: The reserved ID for this request.
        """
        self._selection_contexts[selection_id] = {
            "event": event,
            "songs": songs,
            "player": player,
            "handled": False,
            "expires_at": None,
            "message_id": None,
            "page": 0,
            "mode": "button",
        }

    def _get_selection(self, selection_id: str) -> dict[str, Any] | None:
        """Return a selection context that has not expired."""
        context = self._selection_contexts.get(selection_id)
        if context is None:
            return None
        if context["expires_at"] is None or context["expires_at"] > time.monotonic():
            return context
        if not context["handled"]:
            self._clear_selection(context["event"], selection_id)
        return None

    def _clear_selection(self, event: AstrMessageEvent, selection_id: str) -> None:
        key = self.selection_key(event)
        if self._selection_active.get(key) == selection_id:
            self._selection_active.pop(key)
            # 菜单已失效或已选完，顺手清掉这条会话的旧消息追踪，避免长期堆积
            self._selection_message_ids.pop(key, None)
        self._selection_contexts.pop(selection_id, None)
        timer = self._selection_timers.pop(selection_id, None)
        if timer is not None:
            timer.cancel()

    async def _recall_selection_message(
        self, event: AstrMessageEvent, message_id: str | int | None
    ) -> None:
        if message_id is None:
            return

        try:
            if isinstance(event, AiocqhttpMessageEvent):
                await event.bot.delete_msg(message_id=int(message_id))
            elif isinstance(event, QQOfficialMessageEvent):
                await self._recall_qqofficial_message(event, str(message_id))
        except Exception as e:
            logger.warning(f"Failed to recall song selection message: {e}")

    async def handle_selection_button(self, event: AstrMessageEvent) -> None:
        """Handle a framework button click on a portable song selection."""
        interaction = event.get_button_interaction()
        if interaction is None:
            return
        action_id = str(interaction.action_id or "")
        is_page = action_id in ("music_page_prev", "music_page_next")
        if not action_id.startswith("music_select_") and not is_page:
            return
        data = interaction.data if isinstance(interaction.data, dict) else {}
        selection_id = str(data.get("selection_id") or "")
        context = self._get_selection(selection_id)
        if context and context["event"].get_sender_id() != event.get_sender_id():
            return
        if (
            not context
            or context.get("handled")
            or not self.is_current_selection(context["event"], selection_id)
        ):
            await event.send(event.plain_result("选歌已过期，请重新点歌"))
            event.stop_event()
            return

        if is_page:
            # 翻页：更新页码、撤回旧菜单并重发目标页（边界页点击直接忽略）
            target = data.get("page")
            if isinstance(target, int):
                pages = self._page_count(len(context["songs"]))
                if 0 <= target < pages:
                    await self._goto_selection_page(event, selection_id, target)
            event.stop_event()
            return

        index = data.get("index")
        if isinstance(index, int) and 1 <= index <= len(context["songs"]):
            await self.finish_selection(
                event,
                context["player"],
                context["songs"][index - 1],
                selection_id,
            )
        event.stop_event()

    async def step_selection_page(
        self, event: AstrMessageEvent, selection_id: str, delta: int
    ) -> bool:
        """按增量翻页（供文本/图片模式的文字指令调用）。

        Returns:
            Whether a page change was actually performed.
        """
        context = self._get_selection(selection_id)
        if context is None or context.get("handled"):
            return False
        pages = self._page_count(len(context["songs"]))
        if pages <= 1:
            return False
        target = context.get("page", 0) + delta
        if target < 0 or target >= pages:
            return False
        await self._goto_selection_page(event, selection_id, target)
        return True

    async def _goto_selection_page(
        self, event: AstrMessageEvent, selection_id: str, page: int
    ) -> None:
        """Redraw the selection menu on ``page`` after a page button click."""
        context = self._get_selection(selection_id)
        if context is None or context.get("handled"):
            return
        pages = self._page_count(len(context["songs"]))
        page = max(0, min(page, pages - 1))
        context["page"] = page
        mode = context.get("mode", "button")
        # 撤回上一页菜单，避免聊天里堆积多张选歌卡
        old_id = context.get("message_id")
        if old_id is not None:
            await self._recall_selection_message(context["event"], old_id)
        try:
            if mode == "image":
                message_id = await self._send_song_selection_image(
                    context["event"], context["songs"], context["player"], page=page
                )
            elif mode == "text":
                message_id = await self._send_song_selection_text(
                    context["event"], context["songs"], context["player"],
                    page=page, selection_id=selection_id,
                )
            else:
                message_id = await self._send_selection_button_row(
                    context["event"], context["songs"], context["player"],
                    selection_id, page=page,
                )
        except Exception as exc:  # noqa: BLE001 - 翻页失败保留原菜单状态
            logger.warning(f"Song selection page change failed: {exc}")
            return
        context["message_id"] = message_id
        # 按钮模式原本就有过期计时，翻页后重置给用户新的点击窗口；
        # 文本/图片模式没有这个计时器，生命周期由 session_waiter 管理。
        old_timer = self._selection_timers.pop(selection_id, None)
        if old_timer is not None:
            old_timer.cancel()
            context["expires_at"] = time.monotonic() + self.cfg.search_config.timeout
            self._selection_timers[selection_id] = asyncio.create_task(
                self._expire_selection(context["event"], selection_id)
            )

    async def finish_selection(
        self,
        event: AstrMessageEvent,
        player: BaseMusicPlayer,
        song: Song,
        selection_id: str,
        modes: list[str] | None = None,
    ) -> None:
        """Claim the selection and release it after sending the chosen song.

        Args:
            event: The event that chose the song.
            player: The source of the chosen song.
            song: The selected candidate.
            selection_id: The ID of the menu being handled.
            modes: An optional override for the default send modes.
        """
        context = self._selection_contexts.get(selection_id)
        if (
            context is None
            or context["handled"]
            or not self.is_current_selection(context["event"], selection_id)
        ):
            return
        context["handled"] = True
        try:
            await self.send_song(event, player, song, modes, selection_id)
        finally:
            self._clear_selection(context["event"], selection_id)

    # 封面在卡片上最大只画 340pt（按 1 倍设计稿），再大也只会被缩回去；
    # 解码时直接按最长边 600 截断，既减少 JPEG 解码量也避免多张封面常驻大图。
    COVER_MAX_SIDE = 600

    @classmethod
    def _decode_cover(cls, data: bytes) -> PILImage.Image:
        """解码封面并限制最长边，返回 RGB 图像（可在工作线程中调用）。"""
        with PILImage.open(BytesIO(data)) as image:
            # JPEG 可在解码阶段直接按比例降采样，跳过完整分辨率解码
            image.draft("RGB", (cls.COVER_MAX_SIDE, cls.COVER_MAX_SIDE))
            rgb = image.convert("RGB")
        if max(rgb.size) > cls.COVER_MAX_SIDE:
            rgb.thumbnail(
                (cls.COVER_MAX_SIDE, cls.COVER_MAX_SIDE),
                PILImage.Resampling.LANCZOS,
            )
        return rgb

    async def _build_cover_map(
        self, player: BaseMusicPlayer, cover_urls: list[str]
    ) -> dict[str, PILImage.Image]:
        """Download and decode candidate covers using their source adapter.

        Args:
            player: Adapter responsible for downloading the covers.
            cover_urls: Cover image URLs to decode.

        Returns:
            Successfully decoded covers keyed by their original URL.
        """
        cover_map: dict[str, PILImage.Image] = {}

        async def fetch_cover(cover_url: str) -> None:
            try:
                async with self._cover_request_slots:
                    data = await player.download_cover(cover_url)
                if data:
                    # 图片解码/缩放放到工作线程，避免卡住事件循环
                    cover_map[cover_url] = await asyncio.to_thread(
                        self._decode_cover, data
                    )
            except Exception as exc:
                logger.warning(f"Failed to load cover {cover_url}: {exc}")

        await asyncio.gather(*(fetch_cover(url) for url in dict.fromkeys(cover_urls)))
        return cover_map

    @staticmethod
    async def send_msg(event: AiocqhttpMessageEvent, payloads: dict) -> int | None:
        if event.is_private_chat():
            payloads["user_id"] = event.get_sender_id()
            result = await event.bot.api.call_action("send_private_msg", **payloads)
        else:
            payloads["group_id"] = event.get_group_id()
            result = await event.bot.api.call_action("send_group_msg", **payloads)
        return result.get("message_id")

    async def send_selection(
        self, event: AstrMessageEvent, text: str, *, track: bool = True
    ) -> str | int | None:
        """Send and track a text selection message for later recall.

        Args:
            event: Message event receiving the selection.
            text: Complete selection prompt and candidate list.
            track: Store the ID for callers that manage their own selection.

        Returns:
            The message ID when the platform provides it.
        """
        message_id: str | int | None = None
        if isinstance(event, AiocqhttpMessageEvent):
            payloads = {"message": [{"type": "text", "data": {"text": text}}]}
            message_id = await self.send_msg(event, payloads)
        elif isinstance(event, QQOfficialMessageEvent):
            platform = getattr(event.bot, "platform", None)
            if platform is not None:
                await platform.send_by_session(
                    event.session,
                    MessageChain(chain=[Plain(text=text)]),
                )
                message_id = getattr(platform, "_session_last_message_id", {}).get(
                    event.session_id
                )
            else:
                await event.send(event.plain_result(text))
        else:
            await event.send(event.plain_result(text))

        if track and message_id is not None:
            self._selection_message_ids[self.selection_key(event)] = message_id
        return message_id

    async def _send_song_selection_text(
        self,
        event: AstrMessageEvent,
        songs: list[Song],
        player: BaseMusicPlayer,
        page: int = 0,
        selection_id: str | None = None,
    ) -> str | int | None:
        """Send one page of the text selection in Markdown mode.

        When the platform supports framework buttons the numbered items are
        also exposed as 1~N buttons with a 上一页 / 下一页 row underneath.
        """
        markdown = self._markdown_supported(event)
        text, page, pages, start = self._selection_page_text(
            songs, page, markdown=markdown
        )
        parts: list[Any] = [Plain(text=text)]
        if selection_id is not None and self._buttons_supported(event):
            chunk = songs[start : start + SELECT_PAGE_SIZE]
            parts.extend(
                self._selection_button_rows(chunk, start, page, pages, selection_id)
            )
        elif pages > 1:
            # 无按钮平台：保留文字翻页提示
            hints = []
            if page > 0:
                hints.append("「上一页」")
            if page < pages - 1:
                hints.append("「下一页」")
            parts = [
                Plain(
                    text=f"{text}\n\n回复序号选歌；回复{' 或 '.join(hints)}翻页"
                )
            ]
        return await self._send_portable_selection(
            event, self._selection_message_chain(parts)
        )

    @staticmethod
    def _page_count(song_count: int) -> int:
        """总页数（至少 1 页）。"""
        return max(1, (song_count + SELECT_PAGE_SIZE - 1) // SELECT_PAGE_SIZE)

    @staticmethod
    def _selection_page_text(
        songs: list[Song], page: int, *, markdown: bool = False
    ) -> tuple[str, int, int, int]:
        """Render one page of the numbered candidate list.

        Returns:
            ``(text, page, pages, start_index)`` with ``page`` clamped in range.
        """
        pages = MusicSender._page_count(len(songs))
        page = max(0, min(page, pages - 1))
        start = page * SELECT_PAGE_SIZE
        chunk = songs[start : start + SELECT_PAGE_SIZE]
        bold = "**" if markdown else ""
        lines = [f"{bold}🎵 选一首歌{bold}"]
        if pages > 1:
            lines.append(f"第 {page + 1}/{pages} 页 · 共 {len(songs)} 首")
        for offset, song in enumerate(chunk):
            index = start + offset + 1
            label = song_platform_label(song)
            title = f"{song.name} - {song.artists}" if song.artists else song.name
            suffix = f" · {label}" if label else ""
            lines.append(f"{bold}{index}.{bold} {title}{suffix}")
        return "\n".join(lines), page, pages, start

    def _platform_name(self, event: AstrMessageEvent) -> str:
        try:
            return str(event.get_platform_name() or "")
        except Exception:
            return ""

    def _buttons_supported(self, event: AstrMessageEvent) -> bool:
        """Whether the event's platform can render portable action rows."""
        platform = self._platform_name(event)
        if not platform:
            return False
        platforms = getattr(
            getattr(self.cfg, "send_config", None), "button_platforms", None
        )
        return bool(platforms) and platform in platforms

    def _markdown_supported(self, event: AstrMessageEvent) -> bool:
        """Whether the platform renders Markdown formatting (independent of buttons)."""
        platform = self._platform_name(event)
        if not platform:
            return False
        configured = getattr(
            getattr(self.cfg, "send_config", None), "markdown_platforms", None
        )
        return platform in MARKDOWN_PLATFORMS or (
            bool(configured) and platform in configured
        )

    def _selection_button_rows(
        self,
        chunk: list[Song],
        start: int,
        page: int,
        pages: int,
        selection_id: str,
    ) -> list[ActionRow]:
        """Build number buttons (1~N) and the 上一页 / 下一页 navigation row."""
        timeout = self.cfg.search_config.timeout
        buttons = [
            Button(
                id=f"music_select_{start + offset + 1}",
                label=str(start + offset + 1),
                action=Button.CallbackAction(
                    data={
                        "selection_id": selection_id,
                        "index": start + offset + 1,
                        "page": page,
                    }
                ),
            )
            for offset in range(len(chunk))
        ]
        rows = [
            ActionRow(buttons=buttons[i : i + 5], action_timeout=timeout)
            for i in range(0, len(buttons), 5)
        ]
        if pages > 1:
            # 翻页按钮固定在列表下方一行；边界页点击由回调忽略
            rows.append(
                ActionRow(
                    buttons=[
                        Button(
                            id="music_page_prev",
                            label="上一页",
                            action=Button.CallbackAction(
                                data={"selection_id": selection_id, "page": page - 1}
                            ),
                        ),
                        Button(
                            id="music_page_next",
                            label="下一页",
                            action=Button.CallbackAction(
                                data={"selection_id": selection_id, "page": page + 1}
                            ),
                        ),
                    ],
                    action_timeout=timeout,
                )
            )
        return rows

    @staticmethod
    def _selection_message_chain(parts: list[Any]) -> MessageChain:
        """Build a selection message chain sent in Markdown mode."""
        try:
            return MessageChain(chain=parts, use_markdown_=True)
        except TypeError:
            chain = MessageChain(chain=parts)
            try:
                chain.use_markdown_ = True  # type: ignore[attr-defined]
            except Exception:
                pass
            return chain

    async def _send_selection_button_row(
        self,
        event: AstrMessageEvent,
        songs: list[Song],
        player: BaseMusicPlayer,
        selection_id: str,
        page: int = 0,
    ) -> str | int | None:
        """Send one page of the numbered song menu with clickable buttons.

        Args:
            event: The event requesting the menu.
            songs: Candidate songs in display order.
            player: The source of the candidates.
            selection_id: The callback ID shared by the menu buttons.
            page: Zero-based page index.

        Returns:
            The sent message ID, when available.
        """
        markdown = self._markdown_supported(event)
        text, page, pages, start = self._selection_page_text(
            songs, page, markdown=markdown
        )
        chunk = songs[start : start + SELECT_PAGE_SIZE]
        parts: list[Any] = [Plain(text=text)]
        parts.extend(
            self._selection_button_rows(chunk, start, page, pages, selection_id)
        )
        return await self._send_portable_selection(
            event, self._selection_message_chain(parts)
        )

    async def _send_portable_selection(
        self, event: AstrMessageEvent, chain: MessageChain
    ) -> str | int | None:
        """Send a portable button chain and return the message ID it produces."""
        if isinstance(event, QQOfficialMessageEvent):
            platform = getattr(event.bot, "platform", None)
            if platform is not None:
                # The QQ adapter records the message ID here for menu recall.
                await platform.send_by_session(event.session, chain)
                return getattr(platform, "_session_last_message_id", {}).get(
                    event.session_id
                )
        await event.send(chain)
        return self._sent_message_id(event.get_extra("qq_send_result"))

    @staticmethod
    def _sent_message_id(result: Any) -> str | int | None:
        """Read a message ID from a platform send result."""
        if isinstance(result, dict):
            message_id = result.get("message_id") or result.get("id")
        else:
            message_id = getattr(result, "message_id", None) or getattr(
                result, "id", None
            )
        return message_id if isinstance(message_id, (str, int)) else None

    async def _send_song_selection_image(
        self,
        event: AstrMessageEvent,
        songs: list[Song],
        player: BaseMusicPlayer | None = None,
        page: int = 0,
    ) -> str | int | None:
        pages = self._page_count(len(songs))
        page = max(0, min(page, pages - 1))
        songs = songs[page * SELECT_PAGE_SIZE : (page + 1) * SELECT_PAGE_SIZE]

        async def fetch_missing_cover(source: BaseMusicPlayer, song: Song) -> Song:
            if song.cover_url:
                return song
            try:
                async with self._cover_request_slots:
                    return await source.fetch_extra(song)
            except Exception as exc:
                logger.warning(
                    f"Failed to fetch cover metadata for song {song.id}: {exc}"
                )
                return song

        song_items = songs
        if player is not None:
            song_items = await asyncio.gather(
                *(fetch_missing_cover(player, song) for song in songs)
            )

        cover_urls = [song.cover_url for song in song_items if song.cover_url]
        cover_map = await self._build_cover_map(player, cover_urls) if player else {}
        image_bytes = await self.song_renderer.render_song_list_image(
            song_items, cover_map
        )

        if isinstance(event, AiocqhttpMessageEvent):
            payloads = {
                "message": [
                    {
                        "type": "image",
                        "data": {
                            "file": f"base64://{base64.b64encode(image_bytes).decode()}",
                        },
                    }
                ]
            }
            message_id = await self.send_msg(event, payloads)
        elif isinstance(event, QQOfficialMessageEvent):
            platform = getattr(event.bot, "platform", None)
            if platform is not None:
                await platform.send_by_session(
                    event.session,
                    MessageChain(chain=[Image.fromBytes(image_bytes)]),
                )
                message_id = getattr(platform, "_session_last_message_id", {}).get(
                    event.session_id
                )
            else:
                await event.send(MessageChain(chain=[Image.fromBytes(image_bytes)]))
                message_id = None
        else:
            await event.send(MessageChain(chain=[Image.fromBytes(image_bytes)]))
            message_id = None

        return message_id

    async def send_song_selection(
        self,
        event: AstrMessageEvent,
        songs: list[Song],
        player: BaseMusicPlayer,
        selection_id: str,
    ) -> str | None:
        """Send the next supported menu while the song request is current.

        Args:
            event: The event requesting the menu.
            songs: The candidate songs.
            player: The source of the candidates.
            selection_id: The ID reserved when the command arrived.

        Returns:
            The selected mode, if a current menu is available.
        """
        async with self._get_selection_lock(self.selection_key(event)):
            if not self.is_current_selection(event, selection_id):
                return None
            self._register_selection(event, songs, player, selection_id)
            for mode in ("button", "image", "text"):
                if mode not in self.cfg.search_config.select_modes:
                    continue
                if not self.is_current_selection(event, selection_id):
                    return None
                try:
                    if mode == "button":
                        if (
                            event.get_platform_name()
                            not in self.cfg.send_config.button_platforms
                        ):
                            continue
                        message_id = await self._send_selection_button_row(
                            event, songs, player, selection_id
                        )
                    elif mode == "image":
                        message_id = await self._send_song_selection_image(
                            event, songs, player
                        )
                    else:
                        message_id = await self._send_song_selection_text(
                            event, songs, player, selection_id=selection_id
                        )
                except Exception as e:
                    logger.warning(f"Song selection mode '{mode}' failed: {e}")
                    continue
                selection = self._selection_contexts.get(selection_id)
                if selection is not None:
                    selection["message_id"] = message_id
                    selection["mode"] = mode
                    if mode == "button" and not selection["handled"]:
                        selection["expires_at"] = (
                            time.monotonic() + self.cfg.search_config.timeout
                        )
                        self._selection_timers[selection_id] = asyncio.create_task(
                            self._expire_selection(event, selection_id)
                        )
                return mode if self.is_current_selection(event, selection_id) else None

        logger.error("All configured song selection modes failed")
        return None

    async def _send_card(
        self, event: AiocqhttpMessageEvent, player: BaseMusicPlayer, song: Song
    ) -> bool:
        """发卡片"""
        card_type = song.card_type
        # 原生卡片实测支持性太差，故注释掉
        if not song.audio_url:
            logger.warning(f"Cannot send a music card without audio URL: {song.source}")
            return False
        music_data = {
            "type": card_type or "custom",
            "url": song.page_url or song.audio_url,
            "audio": song.audio_url,
            "title": song.name or "",
            "content": song.artists or "",
            "image": song.cover_url or "",
        }

        payloads = {"message": [{"type": "music", "data": music_data}]}
        try:
            await self.send_msg(event, payloads)
            return True
        except Exception as e:
            logger.warning(f"Native music card send failed: {e}")
            return False

    async def _send_ark_card(
        self, event: AiocqhttpMessageEvent, player: BaseMusicPlayer, song: Song
    ) -> bool:
        """发送签名音乐卡片。"""
        ark = await self.ark_card.fetch(player, song)
        if not ark:
            return False
        data = json.dumps(ark, ensure_ascii=False)
        payloads = {"message": [{"type": "json", "data": {"data": data}}]}
        try:
            await self.send_msg(event, payloads)
            return True
        except Exception as exc:
            logger.warning(f"Ark music card send failed: {type(exc).__name__}")
            return False

    async def _send_record_link(
        self,
        event: AstrMessageEvent,
        audio_url: str,
        song: Song | None = None,
        player: BaseMusicPlayer | None = None,
        localize: bool = True,
    ) -> bool:
        # 直接把 URL 交给 OneBot 时，它会在服务端边下边转码，源站一慢就容易只传出半首。
        # 开启语音转码时先落地到本地，再按本地文件发送，结果稳定得多。
        if (
            localize
            and song is not None
            and player is not None
            and self._transcode_enabled()
        ):
            try:
                local_path = await player.download_audio(song, quality="standard")
            except Exception as exc:
                logger.debug(f"语音链接本地化失败，改为直发链接：{exc}")
                local_path = None
            if local_path:
                if await self._send_record_local(event, local_path, song):
                    return True
        try:
            if (
                isinstance(event, AiocqhttpMessageEvent)
                and self.cfg.send_config.onebot_direct_audio is not False
            ):
                payloads = {
                    "message": [{"type": "record", "data": {"file": audio_url}}]
                }
                return await self.send_msg(event, payloads) is not None
            seg = Record.fromURL(audio_url)
            await event.send(event.chain_result([seg]))
            return True
        except Exception as e:
            logger.error(f"Record link send failed: {e}")
            if _voice_duration_rejected(str(e)):
                self._voice_limit_hit = True
            return False

    def _ffmpeg_path(self) -> str | None:
        """读取配置里的 ffmpeg 路径。"""
        return str(_cfg_value(self.cfg.send_config, "ffmpeg_path", "") or "") or None

    def _transcode_enabled(self) -> bool:
        """语音条是否要转码：格式选「不转码」或旧开关关闭时直接发原文件。"""
        send_cfg = self.cfg.send_config
        if str(_cfg_value(send_cfg, "voice_format", "auto") or "").strip().lower() == "off":
            return False
        return bool(_cfg_value(send_cfg, "voice_transcode", True))

    async def _voice_formats(self, event: AstrMessageEvent) -> list[str]:
        """决定语音条要依次尝试哪些格式。

        ``voice_format`` 为 ``auto``（默认）时，按「该平台上次成功的格式 →
        MP3 → AMR」的顺序尝试；ffmpeg 不带 AMR 编码器时直接跳过 AMR，
        避免重复一次注定失败的转码。

        Args:
            event: 收到点歌请求的事件，用于识别平台。

        Returns:
            待尝试的格式列表，至少包含一项。
        """
        configured = str(
            _cfg_value(self.cfg.send_config, "voice_format", "auto") or "auto"
        ).strip().lower()
        if configured in VOICE_FORMAT_CHOICES:
            return [configured]

        candidates = list(VOICE_FORMAT_CHOICES)
        if not await supports_encoder(AMR_ENCODER, self._ffmpeg_path()):
            candidates = [fmt for fmt in candidates if fmt != "amr"]
        ordered = [
            fmt
            for fmt in self.voice_memory.order(event.get_platform_name())
            if fmt in candidates
        ]
        return ordered or ["mp3"]

    async def _prepare_voice(self, file_path: Path, target_format: str = "mp3") -> Path:
        """把下载到的音频整理成语音条可以完整播放的格式。

        语音条必须交给转码器处理过的标准音频，
        直接把 m4a/flac 改名成 .mp3 发出去，QQ 侧只能解出前面一段。

        Args:
            file_path: 已下载的音频文件。
            target_format: 目标格式（mp3 / amr）。

        Returns:
            可直接发送的音频文件路径。
        """
        send_cfg = self.cfg.send_config
        if not self._transcode_enabled():
            return file_path
        try:
            max_seconds = int(_cfg_value(send_cfg, "voice_max_seconds", 0) or 0)
        except (TypeError, ValueError):
            max_seconds = 0
        try:
            # 大文件按体积降码率，规避平台语音条的软限制（官方文档 20 MB）。
            # 语音条下载已固定低音质，这里主要兜住官方音源/自定义来源的大文件。
            try:
                source_size = file_path.stat().st_size if file_path.is_file() else 0
            except OSError:
                source_size = 0
            bitrate = (
                _voice_bitrate_for_size(source_size)
                if target_format == "mp3"
                else "128k"
            )
            prepared = await prepare_voice(
                file_path,
                ffmpeg=self._ffmpeg_path(),
                target_format=target_format,
                bitrate=bitrate,
                max_seconds=max_seconds,
            )
        except Exception as exc:
            logger.warning(f"语音转码失败，使用原始文件：{exc}")
            return file_path
        if prepared != file_path:
            logger.debug(
                f"语音已转码：{file_path.suffix or '无后缀'} -> {prepared.suffix}，"
                f"{prepared.stat().st_size / 1024:.1f} KB"
            )
        return prepared

    async def _log_voice_duration(self, path: Path, song: Song | None) -> float | None:
        """记录实际发送的语音时长，便于排查"不完整"问题。

        Returns:
            音频真实时长（秒），无法探测时返回 None。
        """
        try:
            duration = await probe_duration(path)
        except Exception:
            duration = None
        if duration is None:
            return None
        expected = (song.duration or 0) / 1000 if song else 0
        detected = sniff_audio_format(path) or "未知"
        message = (
            f"语音时长 {duration:.0f}s"
            f"（文件 {path.stat().st_size / 1024:.1f} KB，实际格式 {detected}）"
        )
        if expected and duration < expected * 0.9:
            logger.warning(f"{message}，与歌曲时长 {expected:.0f}s 不一致，可能不完整")
        else:
            logger.debug(message)
        return duration

    def _voice_hint(self, event: AstrMessageEvent) -> int:
        """返回当前平台语音条的建议上限（秒），仅用于日志备注，0 表示未知。"""
        return VOICE_HINTS.get(event.get_platform_name(), 0)

    async def _notify_voice_failed(
        self, event: AstrMessageEvent, duration: float | None, detail: str = ""
    ) -> None:
        """语音条确实发送失败时提示改用文件发送。

        文案只报告真实失败原因；只有 QQ 官方平台确有 5 分钟时长上限，
        其他平台的时长限制未知，不在此写死具体秒数误导用户。
        """
        length = f"{duration:.0f} 秒，" if duration else ""
        reason = detail or "具体原因见运行日志"
        try:
            await event.send(
                event.plain_result(
                    f"语音条发送失败（{length}{reason}），已改为发送完整音频文件"
                )
            )
        except Exception:
            logger.debug("语音失败提示发送失败")

    def _record_payloads(self, file_path: Path) -> Iterator[dict[str, Any]]:
        """按配置生成语音消息的 OneBot 载荷（惰性生成，避免无谓的 base64 编码）。"""
        style = str(
            _cfg_value(self.cfg.send_config, "voice_payload", "auto") or "auto"
        ).strip()
        order = {
            "file": ("file",),
            "base64": ("base64",),
        }.get(style, ("file", "base64"))

        def build():
            for kind in order:
                if kind == "file":
                    yield {
                        "message": [
                            {
                                "type": "record",
                                "data": {"file": file_path.resolve().as_uri()},
                            }
                        ]
                    }
                    continue
                if file_path.stat().st_size > 8 * 1024 * 1024:
                    logger.debug("音频超过 8MB，跳过 base64 载荷")
                    continue
                encoded = base64.b64encode(file_path.read_bytes()).decode()
                yield {
                    "message": [
                        {"type": "record", "data": {"file": f"base64://{encoded}"}}
                    ]
                }

        return build()

    async def _deliver_record(self, event: AstrMessageEvent, path: Path) -> tuple[bool, str]:
        """把本地音频作为语音条发出去。

        先走 OneBot 的 ``record`` 载荷（共享路径 → base64），再退回 AstrBot 的
        ``Record`` 组件；只要有一路成功就算发送成功。

        Args:
            event: 当前消息事件。
            path: 已转码好的音频文件。

        Returns:
            (是否发送成功, 失败原因摘要)；成功时原因 为空串。
        """
        errors: list[str] = []
        if (
            isinstance(event, AiocqhttpMessageEvent)
            and self.cfg.send_config.onebot_direct_audio is not False
        ):
            for payload in self._record_payloads(path):
                try:
                    if await self.send_msg(event, payload) is not None:
                        return True, ""
                except Exception as exc:
                    errors.append(f"record 载荷：{exc}")
                    logger.info(f"record 载荷发送失败：{exc}")
        try:
            seg = Record.fromFileSystem(str(path.resolve()))
            await event.send(event.chain_result([seg]))
            return True, ""
        except Exception as exc:
            errors.append(f"Record 组件：{exc}")
            logger.warning(f"语音条发送失败：{exc}")
            return False, "；".join(errors[-3:])

    async def _send_record_local(
        self, event: AstrMessageEvent, file_path: Path, song: Song | None = None
    ) -> bool:
        """发送本地语音条，必要时自动切换格式重试。

        先真的发一次，只有所有格式都发送失败（平台拒绝、超限、转码失败）才返回
        False，交给上层退回文件发送。QQ 官方的 5 分钟上限已在 send_song 预检跳过，
        这里处理的是服务端临时拒绝：识别到「时长超过限制」即止损，同一次发送内
        不再重试其余语音方式或直发链接。

        自动模式下会依次尝试 MP3 / AMR，并记住该平台实际可用的格式，下次优先用它。
        """
        try:
            formats = await self._voice_formats(event)
            platform = event.get_platform_name()
            duration: float | None = None
            last_error = ""

            for index, fmt in enumerate(formats):
                prepared = await self._prepare_voice(Path(file_path), fmt)
                duration = duration or await self._log_voice_duration(prepared, song)
                ok, detail = await self._deliver_record(event, prepared)
                if ok:
                    self.voice_memory.mark_ok(platform, fmt)
                    return True
                last_error = detail or last_error
                self.voice_memory.mark_bad(platform, fmt)
                if _voice_dropped_by_adapter(last_error):
                    # 适配器把语音丢成空 markdown：转 silk 失败，与具体格式无关，
                    # 换格式重试必然同样失败，直接退出交给文件发送。
                    logger.warning(
                        "适配器丢弃语音（转 silk 失败，多为缺 pilk/ffmpeg），跳过其余格式"
                    )
                    break
                if _voice_duration_rejected(last_error):
                    # 服务端拒绝超长语音：与格式无关，换格式或直发链接都是同一
                    # 条上传路径，重试只会再白传一遍大文件。
                    self._voice_limit_hit = True
                    logger.warning("服务端拒绝语音（时长超过限制），跳过其余格式")
                    break
                remaining = formats[index + 1 :]
                if remaining:
                    logger.info(f"语音条以 {fmt} 发送失败，改用 {remaining[0]} 重试")

            # 本地文件两路都失败时，非 OneBot 平台再试直发原始链接：
            # 官方适配器常常只认 URL 不认本地路径，这一路成功就不必掉到文件发送。
            audio_url = (song.audio_url or "") if song is not None else ""
            if (
                audio_url
                and not isinstance(event, AiocqhttpMessageEvent)
                and not _voice_dropped_by_adapter(last_error)
                and not _voice_duration_rejected(last_error)
            ):
                try:
                    seg = Record.fromURL(audio_url)
                    await event.send(event.chain_result([seg]))
                    return True
                except Exception as exc:
                    logger.info(f"语音条直发链接失败：{exc}")
                    last_error = (
                        f"直发链接：{exc}" + (f"；{last_error}" if last_error else "")
                    )

            if _voice_dropped_by_adapter(last_error):
                await self._notify_voice_failed(
                    event,
                    duration,
                    "适配器语音转码失败（多为 AstrBot 缺少 pilk 库，"
                    "请在管理面板→插件→安装 pip 库中安装 pilk 后重试）",
                )
            elif _voice_duration_rejected(last_error):
                await self._notify_voice_failed(
                    event,
                    duration,
                    "平台对语音条限制较严（官方语音限制：软限制 20 MB / 硬限制 200 MB），"
                    "长歌或高音质文件容易被拒绝",
                )
            else:
                await self._notify_voice_failed(event, duration, last_error)
            return False
        except Exception as e:
            logger.error(f"Local voice send failed: {e}")
            return False

    async def _send_file_link(
        self, event: AstrMessageEvent, audio_url: str, file_name: str
    ) -> bool:
        try:
            seg_url = File(name=file_name, url=audio_url)
            await event.send(event.chain_result([seg_url]))
            return True
        except Exception as e_url:
            logger.error(f"File link send failed: {e_url}")
            return False

    async def _send_file_local(
        self, event: AstrMessageEvent, file_path: Path, file_name: str
    ) -> bool:
        try:
            seg = File(name=file_name, file=str(file_path.resolve()))
            await event.send(event.chain_result([seg]))
            return True
        except Exception as e:
            logger.error(f"Local file send failed: {e}")
            return False

    async def _send_text(self, event: AstrMessageEvent, audio_url: str) -> bool:
        """发文本"""
        try:
            await event.send(event.plain_result(audio_url))
            return True
        except Exception as e:
            logger.error(f"文本模式发送歌曲失败: {e}")
            return False

    async def _random_comment(
        self, player: BaseMusicPlayer, song: Song
    ) -> str:
        """取一条清洗后的热评文本，取不到返回空串（不发消息）。"""
        entry = await self._random_comment_entry(player, song)
        return entry["content"]

    async def _random_comment_entry(
        self, player: BaseMusicPlayer, song: Song
    ) -> dict:
        """取一条热评（含昵称/点赞数），取不到返回空字典。

        本音源没有热评或获取失败时，用其他启用音源搜同名歌兜底——
        热评内容大体是听众感受，跨平台同曲依然成立。
        """
        entry = await self._comment_entry_from(player, song)
        if entry:
            return entry
        for other in self.music_service.get_players_by_priority():
            if other.platform.name == player.platform.name:
                continue
            try:
                result = await self.music_service.search_songs(
                    f"{song.name or ''} {song.artists or ''}".strip(),
                    platform=other.platform.name,
                    limit=1,
                    fallback=False,
                    require_match=False,
                )
                candidates = list(result.songs) if result.songs else []
                if not candidates:
                    continue
                entry = await self._comment_entry_from(other, candidates[0])
                if entry:
                    return entry
            except Exception:  # noqa: BLE001 - 兜底失败静默跳过
                continue
        return {}

    async def _comment_entry_from(
        self, player: BaseMusicPlayer, song: Song
    ) -> dict:
        """从指定音源取一条热评的结构化信息；失败返回空字典。"""
        try:
            song = await self.music_service.fetch_comments(player, song)
        except Exception:
            return {}
        if not song.comments:
            return {}
        picked = random.choice(song.comments)
        if not isinstance(picked, dict):
            return {}
        content = clean_comment_text(str(picked.get("content") or ""))
        if not content:
            return {}
        try:
            likes = int(picked.get("likedCount") or picked.get("like_count") or 0)
        except (TypeError, ValueError):
            likes = 0
        return {
            "content": content,
            "nickname": clean_comment_text(str(picked.get("nickname") or ""))[:24],
            "likes": likes,
        }

    async def send_comment(
        self, event: AstrMessageEvent, player: BaseMusicPlayer, song: Song
    ) -> bool:
        """Fetch popular comments through the service and send a random comment.

        Args:
            event: Message event receiving the comment.
            player: Source that provided the selected song.
            song: Song whose popular comment should be sent.

        Returns:
            Whether a comment was successfully sent.
        """
        content = await self._random_comment(player, song)
        if not content:
            return False
        try:
            await event.send(event.plain_result(content))
            return True
        except Exception:
            return False

    async def _load_lyrics_cover(
        self, player: BaseMusicPlayer, song: Song
    ) -> PILImage.Image | None:
        """下载封面用于歌词卡片着色；失败时返回 None，不影响出图。"""
        if not song.cover_url:
            return None
        try:
            async with self._cover_request_slots:
                data = await player.download_cover(song.cover_url)
            if not data:
                return None
            return await asyncio.to_thread(self._decode_cover, data)
        except Exception as exc:
            logger.debug(f"歌词封面获取失败：{exc}")
            return None

    async def send_lyrics(
        self,
        event: AstrMessageEvent,
        player: BaseMusicPlayer,
        song: Song,
        comment: str = "",
        comment_nickname: str = "",
        comment_likes: int = 0,
    ) -> bool:
        """发 Apple Music 风格歌曲卡片（可含歌词与热评）。

        没有歌词时不再跳过：卡片退化为横版歌曲展示，仍带封面、信息与热评。
        """
        if not song.lyrics:
            try:
                await player.fetch_lyrics(song)
            except Exception as exc:  # noqa: BLE001 - 取歌词失败仍出歌曲卡
                logger.debug(f"【{song.name}】歌词获取失败：{exc}")
        if song.lyrics:
            await player.resolve_lyrics(song)
        show_lyrics = bool(
            _cfg_value(self.cfg.send_config, "lyrics_card_show_lyrics", True)
        )
        if not show_lyrics:
            # 关闭卡片歌词时不额外等待歌词接口，直接出纯歌曲卡
            song.lyrics = ""
        try:
            cover = await self._load_lyrics_cover(player, song)
            minutes, seconds = divmod(int((song.duration or 0) / 1000), 60)
            image = await asyncio.to_thread(
                self.lyrics_renderer.draw_lyrics,
                song.lyrics,
                title=song.name or "",
                artist=song.artists or "",
                platform=song_platform_label(song),
                duration=f"{minutes}:{seconds:02d}" if song.duration else "",
                cover=cover,
                comment=comment,
                comment_nickname=comment_nickname,
                comment_likes=comment_likes,
                quality=str(song.quality or ""),
                background=_cfg_value(
                    self.cfg.send_config, "lyrics_background", "dynamic"
                ),
                ratio=_cfg_value(self.cfg.send_config, "lyrics_card_ratio", "auto"),
                show_lyrics=show_lyrics,
            )
            await event.send(MessageChain(chain=[Image.fromBytes(image)]))
            return True
        except Exception as e:
            logger.error(f"【{song.name}】歌曲卡片渲染/发送失败: {e}")
            return False

    def _get_sender(self, mode: str):
        return {
            "native_card": self._send_card,
            "ark_card": self._send_ark_card,
        }.get(mode)

    def _is_mode_supported(self, mode: str, event: AstrMessageEvent) -> bool:
        platform = event.get_platform_name()
        match mode:
            case "text":
                return True
            case "native_card":
                return platform == "aiocqhttp"
            case "ark_card":
                return platform == "aiocqhttp"
            case "record_link" | "record_local":
                return platform not in self.cfg.send_config.record_unsupported
            case "file_link" | "file_local":
                return platform not in self.cfg.send_config.file_unsupported
            case _:
                return False

    def _trace_send(
        self,
        player: BaseMusicPlayer,
        song: Song,
        ok: bool,
        detail: str,
        started: float,
    ) -> None:
        """Record one delivery attempt for the plugin console."""
        telemetry = getattr(getattr(self, "music_service", None), "telemetry", None)
        if telemetry is None:
            return
        telemetry.record(
            "send",
            ok=ok,
            platform=player.platform.name,
            query=" ".join(value for value in (song.name, song.artists) if value),
            detail=detail,
            ms=(time.perf_counter() - started) * 1000,
        )

    def _trace_download(
        self,
        player: BaseMusicPlayer,
        song: Song,
        ok: bool,
        started: float,
        detail: str = "",
    ) -> None:
        """Record an audio download so it shows up in the activity log."""
        telemetry = getattr(getattr(self, "music_service", None), "telemetry", None)
        if telemetry is None:
            return
        telemetry.record(
            "download",
            ok=ok,
            platform=player.platform.name,
            query=" ".join(value for value in (song.name, song.artists) if value),
            detail=detail or ("已下载音频" if ok else "音频下载失败"),
            ms=(time.perf_counter() - started) * 1000,
        )

    def _trace_resolve(
        self,
        player: BaseMusicPlayer,
        song: Song,
        ok: bool,
        started: float,
        detail: str = "",
    ) -> None:
        """Record a playback-URL resolution so it shows up in the activity log."""
        telemetry = getattr(getattr(self, "music_service", None), "telemetry", None)
        if telemetry is None:
            return
        telemetry.record(
            "resolve",
            ok=ok,
            platform=player.platform.name,
            query=" ".join(value for value in (song.name, song.artists) if value),
            detail=detail
            or ("已取到播放地址" if ok else "未取到播放地址"),
            ms=(time.perf_counter() - started) * 1000,
        )

    async def _switch_source_and_send(
        self,
        event: AstrMessageEvent,
        player: BaseMusicPlayer,
        song: Song,
        modes: list[str],
        selection_id: str | None,
    ) -> tuple[bool, bool] | None:
        """当前音源送不出歌时，自动改用其他启用音源（运行时智能切换）。

        按音源优先级在其他音源里搜同名歌，静默重走完整发送链路；任一音源
        成功即提示用户实际使用的音源。全部失败返回 None，交回原失败流程。

        Returns:
            (送达与否, 是否发过热评)；切换成功时返回，否则 None。
        """
        keyword = f"{song.name or ''} {song.artists or ''}".strip()
        if not keyword:
            return None
        for other in self.music_service.get_players_by_priority():
            if other.platform.name == player.platform.name:
                continue
            try:
                result = await self.music_service.search_songs(
                    keyword,
                    platform=other.platform.name,
                    limit=1,
                    fallback=False,
                    require_match=False,
                )
                candidates = list(result.songs) if result.songs else []
                if not candidates:
                    logger.info(f"智能切换：{other.platform.display_name} 未搜到「{keyword}」")
                    continue
                ok, comment_sent = await self.send_song(
                    event,
                    other,
                    candidates[0],
                    modes=modes,
                    selection_id=selection_id,
                    _switched=True,
                )
            except Exception as exc:  # noqa: BLE001 - 单个音源失败不阻断切换
                logger.warning(f"智能切换到 {other.platform.display_name} 失败：{exc}")
                continue
            if ok:
                try:
                    await event.send(
                        event.plain_result(
                            f"原音源 {player.platform.display_name} 送歌失败，"
                            f"已自动切换音源：{other.platform.display_name}"
                        )
                    )
                except Exception:  # noqa: BLE001 - 提示失败不影响送达
                    pass
                return True, comment_sent
        logger.warning(f"智能切换：所有音源均无法送达「{song.name}」")
        return None

    async def send_song(
        self,
        event: AstrMessageEvent,
        player: BaseMusicPlayer,
        song: Song,
        modes: list[str] | None = None,
        selection_id: str | None = None,
        _switched: bool = False,
    ) -> tuple[bool, bool]:
        started = time.perf_counter()
        key = self.selection_key(event)
        tracked_message_id = (
            self._selection_message_ids.get(key) if selection_id is None else None
        )
        target_modes = modes or self.cfg.send_config.send_modes
        needs_audio = any(
            m not in ("native_card", "ark_card", "text") for m in target_modes
        )

        if not song.audio_url or not song.cover_url:
            resolve_started = time.perf_counter()
            try:
                song = await player.fetch_extra(song)
                self._trace_resolve(
                    player, song, bool(song.audio_url), resolve_started
                )
            except Exception as exc:
                self._trace_resolve(
                    player, song, False, resolve_started, detail=str(exc)
                )

        # record_local / file_local 自己会解析并下载音频，无需提前拿到链接
        has_local_mode = any(m in ("record_local", "file_local") for m in target_modes)
        if (
            needs_audio
            and not song.audio_url
            and not has_local_mode
            and target_modes
            and target_modes[0] != "native_card"
        ):
            if not _switched:
                switched = await self._switch_source_and_send(
                    event, player, song, target_modes, selection_id
                )
                if switched is not None:
                    return switched
            await event.send(event.plain_result(f"【{song.name}】音频获取失败"))
            self._trace_send(player, song, False, "音频获取失败", started)
            return False, False

        logger.debug(
            f"{event.get_sender_name()}（{event.get_sender_id()}）点歌："
            f"{player.platform.display_name} -> {song.name}_{song.artists}"
            f"音频链接：{song.audio_url}, 封面链接：{song.cover_url}"
        )
        sent = False
        target_modes = modes if modes is not None else self.cfg.send_config.send_modes
        voice_downloaded = False
        send_stage_note = ""
        self._voice_limit_hit = False

        # 预检：时长超过语音条上限时直接跳过所有语音方式。
        # 否则适配器会对同一次上传退避重试 5 次（2+4+8+16 秒），且本地
        # 还会依次尝试 MP3/AMR/直发链接各来一遍，白等近 2 分钟仍被拒绝。
        voice_max_seconds = 0
        try:
            voice_max_seconds = int(
                _cfg_value(self.cfg.send_config, "voice_max_seconds", 0) or 0
            )
        except (TypeError, ValueError):
            pass
        if (
            event.get_platform_name() in QQ_OFFICIAL_PLATFORMS
            and _voice_duration_over_limit(song.duration, voice_max_seconds)
        ):
            self._voice_limit_hit = True
            logger.info(
                f"【{song.name}】时长 {(song.duration or 0) / 1000:.0f}s 超过 QQ 官方语音条 "
                f"{VOICE_DURATION_LIMIT_SEC // 60} 分钟上限，跳过语音直接发文件"
            )
            await self._notify_voice_failed(
                event,
                (song.duration or 0) / 1000,
                f"QQ 官方语音条限 {VOICE_DURATION_LIMIT_SEC // 60} 分钟",
            )

        for mode in target_modes:
            if mode in ("record_link", "record_local") and self._voice_limit_hit:
                logger.info("语音时长超限，跳过语音方式")
                continue
            if mode == "native_card" and not song.card_type:
                logger.debug(
                    f"{player.platform.name} does not support card sending; skipping"
                )
                continue
            if mode == "ark_card" and not (self.cfg.send_config.ark_key or "").strip():
                logger.debug("Ark card API key is not configured; skipping")
                continue
            if not self._is_mode_supported(mode, event):
                logger.debug(f"{mode} 不支持，跳过")
                continue

            try:
                if mode == "record_link":
                    ok = bool(song.audio_url) and await self._send_record_link(
                        event, song.audio_url, song, player, not voice_downloaded
                    )
                elif mode == "record_local":
                    # 语音条固定用最低音质，体积小、转码快，也更不容易被截断
                    voice_downloaded = True
                    download_started = time.perf_counter()
                    file_path = await player.download_audio(song, quality="standard")
                    if not file_path:
                        # 有的音源没有 128k 档（内置 LX 就是），退回 320k 再转码，
                        # 否则语音条会整条失败，白白掉到文件发送。
                        logger.info(f"【{song.name}】128k 不可用，改用 320k 下载语音条")
                        file_path = await player.download_audio(song, quality="320k")
                    download_cost = time.perf_counter() - download_started
                    self._trace_download(player, song, bool(file_path), download_started)
                    if not file_path:
                        logger.error(f"【{song.name}】下载失败")
                        ok = False
                    else:
                        deliver_started = time.perf_counter()
                        ok = await self._send_record_local(event, file_path, song)
                        deliver_cost = time.perf_counter() - deliver_started
                        send_stage_note = (
                            f"｜语音下载 {download_cost:.1f}s，"
                            f"转码+发送 {deliver_cost:.1f}s"
                        )
                        logger.info(
                            f"【{song.name}】语音条耗时：下载 {download_cost:.1f}s，"
                            f"转码+发送 {deliver_cost:.1f}s"
                            f"（发送含适配器 silk 转码与上传）"
                        )
                elif mode == "file_link":
                    ok = bool(song.audio_url) and await self._send_file_link(
                        event,
                        song.audio_url,
                        f"{song.name}_{song.artists}.mp3",
                    )
                elif mode == "file_local":
                    download_started = time.perf_counter()
                    file_path = await player.download_audio(
                        song, quality=getattr(player.platform_cfg, "quality", None)
                    )
                    self._trace_download(player, song, bool(file_path), download_started)
                    if not file_path:
                        logger.error(f"【{song.name}】下载失败")
                        ok = False
                    else:
                        ok = await self._send_file_local(
                            event,
                            file_path,
                            f"{song.name}_{song.artists}{file_path.suffix}",
                        )
                elif mode == "text":
                    ok = bool(song.audio_url) and await self._send_text(
                        event, song.audio_url
                    )
                else:
                    sender = self._get_sender(mode)
                    if not sender:
                        continue
                    ok = await sender(event, player, song)  # type: ignore
            except Exception as e:
                logger.error(f"{mode} 发送异常: {e}")
                ok = False

            if ok:
                logger.debug(f"{mode} 发送成功")
                sent = True
                break
            else:
                logger.debug(f"{mode} 发送失败，尝试下一种")

        if not sent:
            if not _switched:
                switched = await self._switch_source_and_send(
                    event, player, song, target_modes, selection_id
                )
                if switched is not None:
                    return switched
            await event.send(event.plain_result("歌曲发送失败"))
            self._trace_send(player, song, False, "全部发送方式失败", started)
            return False, False

        self._trace_send(
            player,
            song,
            True,
            f"已送达（{song.quality}）{send_stage_note}" if song.quality else f"已送达{send_stage_note}",
            started,
        )
        try:
            await self.music_service.store.record_play(player.platform.name, song)
        except Exception:
            logger.exception("Failed to record music history after sending a song")

        recall_event = event
        recall_message_id: str | int | None = None
        if selection_id is None:
            if self._selection_message_ids.get(key) == tracked_message_id:
                recall_message_id = self._selection_message_ids.pop(key, None)
        else:
            selection = self._selection_contexts.get(selection_id)
            if selection is not None:
                recall_event = selection["event"]
                recall_message_id = selection.get("message_id")
            self._clear_selection(recall_event, selection_id)
        if self.cfg.search_config.recall_select:
            await self._recall_selection_message(recall_event, recall_message_id)

        comment_sent = False
        want_lyrics = self.cfg.send_config.enable_lyrics
        want_comments = self.cfg.send_config.enable_comments
        if want_lyrics:
            # 歌曲卡片与热评合并成一张发送，避免刷屏
            entry = await self._random_comment_entry(player, song) if want_comments else {}
            if entry.get("content"):
                comment_sent = True
            await self.send_lyrics(
                event, player, song,
                comment=entry.get("content", ""),
                comment_nickname=entry.get("nickname", ""),
                comment_likes=entry.get("likes", 0),
            )
        elif want_comments:
            comment_sent = await self.send_comment(event, player, song)

        return True, comment_sent

    async def send_audio(
        self,
        event: AstrMessageEvent,
        *,
        path: Path | None = None,
        url: str | None = None,
        name: str = "",
        artist: str = "",
    ) -> bool:
        """Send an existing audio resource through the configured fallback chain.

        Args:
            event: Message event receiving the audio.
            path: Existing local audio file. The caller retains ownership.
            url: Publicly accessible audio URL.
            name: Display name used for file messages.
            artist: Optional artist used for file messages.

        Returns:
            Whether one compatible send mode succeeded.

        Raises:
            ValueError: If neither a valid local path nor URL is provided.
        """
        file_path = Path(path).resolve() if path is not None else None
        audio_url = (url or "").strip()
        if file_path is not None and not file_path.is_file():
            raise ValueError(f"Audio file does not exist: {file_path}")
        if file_path is None and not audio_url:
            raise ValueError("A local audio path or public URL is required")

        base_name = "_".join(part for part in (name.strip(), artist.strip()) if part)
        if not base_name:
            base_name = file_path.stem if file_path is not None else "audio"
        suffix = file_path.suffix if file_path is not None else ".mp3"
        file_name = f"{base_name}{suffix}"

        for mode in self.cfg.send_config.send_modes:
            if not self._is_mode_supported(mode, event):
                logger.debug(f"{mode} is unsupported on this platform; skipping")
                continue
            try:
                if mode == "record_local" and file_path is not None:
                    sent = await self._send_record_local(event, file_path)
                elif mode == "record_link" and audio_url:
                    sent = await self._send_record_link(event, audio_url)
                elif mode == "file_local" and file_path is not None:
                    sent = await self._send_file_local(event, file_path, file_name)
                elif mode == "file_link" and audio_url:
                    sent = await self._send_file_link(event, audio_url, file_name)
                elif mode == "text" and audio_url:
                    sent = await self._send_text(event, audio_url)
                else:
                    continue
            except Exception as exc:
                logger.error(f"{mode} audio send failed: {exc}")
                sent = False
            if sent:
                logger.debug(f"{mode} audio send succeeded")
                message_id = self._selection_message_ids.pop(
                    self.selection_key(event), None
                )
                if self.cfg.search_config.recall_select:
                    await self._recall_selection_message(event, message_id)
                return True

        await event.send(event.plain_result("音频发送失败"))
        return False
