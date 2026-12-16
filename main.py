import asyncio
import random
import shlex

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Image, Plain
from astrbot.api.star import Context, Star
from astrbot.core.config.astrbot_config import AstrBotConfig
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.star.filter.command import GreedyStr
from astrbot.core.utils.session_waiter import (
    SessionController,
    SessionFilter,
    session_waiter,
)

from .core.audio_tools import (
    AMR_ENCODER,
    find_ffmpeg,
    list_encoders,
    register_binary_dir,
)
from .core.auto_probe import AutoProbeScheduler
from .core.config import PluginConfig
from .core.ffmpeg_installer import InstallResult, install_ffmpeg, managed_bin_dir
from .core.lx_sources import autofill_service_url
from .core.lyrics_renderer import LyricsRenderer
from .core.model import Playlist, Song
from .core.music_service import MusicService
from .core.platform import BaseMusicPlayer
from .core.public_api import MusicApi
from .core.sender import MusicSender, parse_page_command
from .core.song_renderer import CardRenderer
from .core.utils import parse_user_input
from .core.web_controller import WebController

# 账号类命令，避免被点歌前缀误判
ACCOUNT_COMMANDS: tuple[str, ...] = (
    "点歌登录",
    "我的歌单",
    "账号歌单",
    "歌单点歌",
    "歌单抽歌",
    "每日推荐",
    "今日推荐",
    "登录状态",
    "音源状态",
    "安装音频工具",
    "更新音频工具",
    "音频工具",
)


class MusicSelectionFilter(SessionFilter):
    def __init__(self, selection_id: str):
        self.selection_id = selection_id

    def filter(self, event: AstrMessageEvent) -> str:
        return f"music-selection:{self.selection_id}:{MusicSender.selection_key(event)}"


class MusicPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.context = context
        self.cfg = PluginConfig(config, context)
        self.lyrics_renderer = LyricsRenderer(self.cfg.font_path)
        self.song_renderer = CardRenderer(self.cfg)
        self.music_service = MusicService(self.cfg)
        self.web_controller = WebController(
            context,
            self.cfg,
            self.music_service,
            reload_hook=self.rebuild_trigger_routes,
        )
        self.sender = MusicSender(
            self.cfg,
            self.lyrics_renderer,
            self.song_renderer,
            self.music_service,
        )
        self.music_api = MusicApi(self.music_service, self.sender)
        self.trigger_routes: dict[str, tuple[BaseMusicPlayer, str | None]] = {}
        self._account_playlists: dict[str, tuple[BaseMusicPlayer, list[Playlist]]] = {}
        self._audio_task: asyncio.Task | None = None
        self._auto_probe_task: asyncio.Task | None = None
        self._auto_probe: AutoProbeScheduler | None = None
        register_binary_dir(managed_bin_dir(self.cfg.data_dir))

    async def initialize(self) -> None:
        """Initialize music sources and command routes.

        Raises:
            BaseException: If initialization fails, after releasing resources.
        """
        try:
            await self.music_service.initialize()
            self.rebuild_trigger_routes()
            self._autofill_lx_service_url()
            self._ensure_audio_tools()
            self._start_auto_probe()
        except BaseException:
            await self.terminate()
            raise

    def _autofill_lx_service_url(self) -> None:
        """Persist the matched service URL when ``base_url`` is left empty.

        The LX adapter resolves the endpoint on the fly (subscription, imported
        script, built-in source, then the default fallback). Writing the value
        back once makes it visible and overridable in the plugin config page.
        """
        describe = getattr(self.music_service.get_player("lx"), "describe_source", None)
        if not callable(describe):
            return
        try:
            info = describe()
        except Exception as exc:
            logger.warning(f"LX service URL autofill skipped: {exc}")
            return
        matched = autofill_service_url(self.cfg, info)
        if matched:
            self.cfg.save_config()
            logger.info(f"服务地址已自动匹配并回填：{matched}")

    def rebuild_trigger_routes(self) -> None:
        """Bind song prefixes to the current LX source instance.

        Called after initial load and after the console reloads sources, because
        the prefix routes hold the live adapter objects.
        """
        self.trigger_routes.clear()
        lx_player = next(
            (
                player
                for player in self.music_service.players
                if player.platform.name == "lx"
            ),
            None,
        )
        if lx_player:
            for prefix, sub_source in self.cfg.song_prefix_routes():
                self.trigger_routes[prefix.lower()] = (lx_player, sub_source)
        logger.debug(f"Registered song prefixes: {list(self.trigger_routes)}")

    async def terminate(self) -> None:
        """Release message and music resources owned by the plugin."""
        if self._auto_probe_task and not self._auto_probe_task.done():
            self._auto_probe_task.cancel()
            await asyncio.gather(self._auto_probe_task, return_exceptions=True)
        self._auto_probe_task = None
        if self._audio_task and not self._audio_task.done():
            self._audio_task.cancel()
            await asyncio.gather(self._audio_task, return_exceptions=True)
        try:
            await self.sender.close()
        finally:
            try:
                await self.music_service.close()
            finally:
                self.trigger_routes.clear()

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("点歌登录")
    async def login_music(self, event: AstrMessageEvent, keyword: GreedyStr) -> None:
        """按关键词查找音源并扫码登录"""

        async def on_qr(image: bytes) -> None:
            await event.send(
                MessageChain([Plain("请扫码登录"), Image.fromBytes(image)])  # type: ignore
            )

        async def on_message(message: str) -> None:
            await event.send(event.plain_result(message))

        try:
            await self.music_service.start_login(keyword, on_qr, on_message)
        except ValueError as exc:
            await on_message(str(exc))
        finally:
            event.stop_event()

    @filter.command("一起听")
    async def share_listening_link(self, event: AstrMessageEvent):
        """发送听歌房链接。"""
        yield event.plain_result(self.cfg.listening_room_url)

    # ---------- 账号相关命令 ----------

    @staticmethod
    def _command_arg(event: AstrMessageEvent, *names: str) -> str:
        """Return the text following one of the accepted command words."""
        message = event.message_str.strip()
        for name in sorted(names, key=len, reverse=True):
            if message.lower().startswith(name.lower()):
                return message[len(name) :].strip()
        return message

    @filter.command("登录状态", alias={"音源状态"})
    async def login_status(self, event: AstrMessageEvent):
        """查看已启用音源及其登录状态。"""
        lines = ["音源状态："]
        for player in self.music_service.get_players_by_priority():
            name = player.platform.display_name
            if player.platform.name == "lx":
                lines.append(f"· {name}：内置聚合音源，无需登录")
                continue
            state = "已登录" if player.is_logged_in() else "未登录（仅免费音质）"
            lines.append(f"· {name}：{state}")
        if not self.music_service.logged_in_players():
            lines.append("\n登录方式：在插件配置的「官方音源」中填入 Cookie 并启用。")
        yield event.plain_result("\n".join(lines))

    # ---------- 音频工具 ----------

    def _ensure_audio_tools(self) -> None:
        """启动时确认 ffmpeg 可用；缺失且允许时后台静默安装，不阻塞启动。"""
        send_cfg = self.cfg.send_config
        ffmpeg_path = str(getattr(send_cfg, "ffmpeg_path", "") or "")
        if find_ffmpeg(ffmpeg_path or None):
            return
        if getattr(send_cfg, "ffmpeg_auto_install", True) is False:
            logger.info(
                "未检测到 ffmpeg：语音条转码不可用，可在群里发送「安装音频工具」自动安装"
            )
            return
        logger.info("未检测到 ffmpeg，开始后台安装（会放入插件数据目录的 bin/）")
        self._audio_task = asyncio.create_task(self._install_audio_tools())

    def _start_auto_probe(self) -> None:
        """启动每天定时的音源自动检测（后台任务，不阻塞点歌）。"""
        probe = getattr(self.web_controller, "lx_probe", None)
        if probe is None:
            return
        scheduler = AutoProbeScheduler(
            self.cfg,
            probe,
            lambda: self.music_service.get_player("lx"),
            persist=self.cfg.save_config,
        )
        self._auto_probe = scheduler
        # 常驻的只是一次低频配置检查；即使启动时关闭，也能在 WebUI
        # 开启后自动进入每日排程，无需重启插件。
        self._auto_probe_task = asyncio.create_task(scheduler.run_forever())
        if scheduler.enabled:
            logger.info(f"音源自动检测已开启：每天 {scheduler.hour:02d}:00 后台探测")
        else:
            logger.debug("音源自动检测未开启（可在 WebUI「换源顺序」里打开）")

    async def _install_audio_tools(self, force: bool = False) -> InstallResult:
        """下载或更新插件自带的 ffmpeg。

        Args:
            force: 已存在时是否重新下载（用于补上 AMR 编码器）。

        Returns:
            安装结果，含实际可用的编码器。
        """
        result = await install_ffmpeg(
            self.cfg.data_dir,
            proxy=str(getattr(self.cfg.lx_settings, "proxy", "") or "") or None,
            force=force,
        )
        logger.info(f"[music] {result.describe()}")
        return result

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("安装音频工具", alias={"更新音频工具", "音频工具"})
    async def install_audio_tools(self, event: AstrMessageEvent):
        """下载带 AMR 编码器的 ffmpeg，供语音条转码使用。"""
        ffmpeg_path = str(getattr(self.cfg.send_config, "ffmpeg_path", "") or "")
        current = find_ffmpeg(ffmpeg_path or None)
        if current:
            encoders = await list_encoders(current)
            if AMR_ENCODER in encoders:
                yield event.plain_result(
                    f"ffmpeg 已就绪：{current}\nMP3 与 AMR 编码器都可用，不需要重复安装。"
                )
                return

        yield event.plain_result(
            "开始下载 ffmpeg（体积约 30–90 MB，网速慢时可能要几分钟）…"
        )
        result = await self._install_audio_tools(force=bool(current))
        message = f"{result.ffmpeg}\n{result.describe()}" if result.ok else result.describe()
        active = find_ffmpeg(ffmpeg_path or None)
        if result.ok and ffmpeg_path and active != result.ffmpeg:
            message += "\n注意：配置里指定了 ffmpeg_path，仍会优先用它；想用新装的请把该项清空。"
        yield event.plain_result(message)

    @filter.command("每日推荐", alias={"今日推荐"})
    async def daily_recommend(self, event: AstrMessageEvent):
        """从已登录账号的每日推荐中随机发一首。"""
        platform = self._command_arg(event, "每日推荐", "今日推荐")
        try:
            player, songs = await self.music_service.daily_songs(platform, limit=30)
        except (ValueError, RuntimeError) as exc:
            yield event.plain_result(str(exc))
            return
        song = random.choice(songs)
        logger.info(
            f"每日推荐：{player.platform.display_name} / {song.name} - {song.artists}"
        )
        sent, _ = await self.sender.send_song(event, player, song)
        if not sent:
            yield event.plain_result(f"【{song.name}】发送失败，换个音源再试试")

    @filter.command("我的歌单", alias={"账号歌单"})
    async def my_playlists(self, event: AstrMessageEvent):
        """列出已登录账号的歌单。"""
        platform = self._command_arg(event, "我的歌单", "账号歌单")
        try:
            player, playlists = await self.music_service.user_playlists(
                platform, limit=50
            )
        except (ValueError, RuntimeError) as exc:
            yield event.plain_result(str(exc))
            return

        shown = playlists[:30]
        lines = [f"【{player.platform.display_name}】共 {len(playlists)} 个歌单："]
        for index, item in enumerate(shown, 1):
            suffix = f" · {item.description}" if item.description else ""
            lines.append(f"{index}. {item.name}{suffix}")
        if len(playlists) > len(shown):
            lines.append(f"…… 其余 {len(playlists) - len(shown)} 个未显示")
        lines.append("发送「歌单点歌 序号」随机播放该歌单中的一首")

        self._account_playlists[event.unified_msg_origin] = (player, playlists)
        yield event.plain_result("\n".join(lines))

    @filter.command("歌单点歌", alias={"歌单抽歌"})
    async def playlist_song(self, event: AstrMessageEvent):
        """从我的歌单中随机点一首歌。"""
        arg = self._command_arg(event, "歌单点歌", "歌单抽歌")
        cached = self._account_playlists.get(event.unified_msg_origin)
        if cached is None:
            yield event.plain_result("请先发送「我的歌单」获取歌单列表")
            return
        player, playlists = cached

        if not arg:
            yield event.plain_result("请指定歌单序号，例如：歌单点歌 3")
            return
        target = None
        if arg.isdigit():
            index = int(arg)
            if 1 <= index <= len(playlists):
                target = playlists[index - 1]
        else:
            keyword = arg.casefold()
            target = next(
                (item for item in playlists if keyword in item.name.casefold()), None
            )
        if target is None:
            yield event.plain_result(f"没有匹配的歌单：{arg}")
            return

        try:
            playlist = await player.fetch_playlist(target.id, limit=300)
        except Exception as exc:
            logger.warning(f"Playlist {target.id} could not be loaded: {exc}")
            yield event.plain_result(f"歌单《{target.name}》读取失败：{exc}")
            return
        if not playlist.songs:
            yield event.plain_result(f"歌单《{target.name}》里没有可播放的歌曲")
            return

        song = random.choice(playlist.songs)
        logger.info(
            f"歌单点歌：{target.name} / {song.name} - {song.artists}"
        )
        sent, _ = await self.sender.send_song(event, player, song)
        if not sent:
            yield event.plain_result(f"【{song.name}】发送失败，请稍后再试")

    @filter.command("点歌")
    async def search_song(self, event: AstrMessageEvent):
        """点歌 <歌手歌名>, 也可用命令：网易点歌 NJ点歌 QQ点歌..."""
        # 此函数仅用于注册显示命令
        pass

    def _parse_song_request(
        self, event: AstrMessageEvent
    ) -> tuple[str, str, int] | None:
        if not self.music_service.players or not self.trigger_routes:
            return None
        message = event.message_str.strip()
        if not message:
            return None
        lower_message = message.lower()
        if lower_message.startswith(ACCOUNT_COMMANDS):
            return None

        commands = tuple(self.trigger_routes.keys())
        head, _, tail = message.partition(" ")
        cmd = head.lower()
        arg = tail.strip()
        if cmd not in commands:
            cmd = ""
            arg = ""
            for command in sorted(commands, key=len, reverse=True):
                if command in ACCOUNT_COMMANDS or not lower_message.startswith(command):
                    continue
                cmd = command
                arg = message[len(command):].strip()
                break

        if not cmd or not arg:
            return None
        parts = arg.rsplit(maxsplit=1)
        if parts[-1].isdecimal():
            return cmd, parts[0] if len(parts) == 2 else "", int(parts[-1])
        return cmd, arg, 0

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_search_song(self, event: AstrMessageEvent):
        request = self._parse_song_request(event)
        if request is None:
            return
        if not request[1]:
            await event.send(event.plain_result("未指定歌名"))
            return
        selection_id = self.sender.begin_selection(event)
        while self.sender.is_current_selection(event, selection_id):
            cmd, song_name, index = request
            player, source = self.trigger_routes.get(cmd, (None, None))
            is_all = source is None
            button_menu = False
            try:
                result = await self.music_service.search_songs(
                    song_name,
                    platform=player.platform.name if player else "",
                    sub_source=source,
                    limit=self.cfg.real_song_limit,
                    fallback=is_all,
                    require_match=is_all,
                    match_title_or_artist=is_all,
                )
                if not self.sender.is_current_selection(event, selection_id):
                    return
                songs, player = result.songs, result.player
                if not songs or player is None:
                    attempted = "、".join(result.attempted_sources) or "无可用音源"
                    await event.send(
                        event.plain_result(
                            f"未找到可靠匹配歌曲：{song_name}\n已尝试音源：{attempted}"
                        )
                    )
                    return
                if len(songs) == 1:
                    index = 1
                if 1 <= index <= len(songs):
                    await self.sender.send_song(
                        event, player, songs[index - 1], selection_id=selection_id
                    )
                    return

                mode = await self.sender.send_song_selection(
                    event, songs, player, selection_id
                )
                button_menu = mode == "button"
                if mode not in {
                    "image",
                    "text",
                } or not self.sender.is_current_selection(event, selection_id):
                    return
                replacement = await self._wait_for_song_choice(
                    event, selection_id, songs, player
                )
                if replacement is None:
                    return
            finally:
                event.stop_event()
                if not button_menu:
                    self.sender.cancel_pending_selection(event, selection_id)

            event, request, selection_id = replacement

    async def _wait_for_song_choice(
        self,
        event: AstrMessageEvent,
        selection_id: str,
        songs: list[Song],
        player: BaseMusicPlayer,
    ) -> tuple[AstrMessageEvent, tuple[str, str, int], str] | None:
        """Wait for a numbered reply or hand off a new command after waiter cleanup.

        Args:
            event: The event that requested the candidate list.
            selection_id: The ID of the candidate list.
            songs: The displayed candidates.
            player: The source of the candidates.

        Returns:
            The follow-up event, parsed request, and reserved ID, if replaced.
        """
        replacement = None

        @session_waiter(timeout=self.cfg.search_config.timeout)
        async def wait_for_reply(
            controller: SessionController, reply: AstrMessageEvent
        ):
            nonlocal replacement
            # 只有发起点歌的人才能选歌，其他人发的数字/指令一律忽略
            if reply.get_sender_id() != event.get_sender_id():
                return
            request = self._parse_song_request(reply)
            if request is not None and request[1]:
                replacement = (reply, request, self.sender.begin_selection(reply))
                controller.stop()
                return
            if not self.sender.is_current_selection(event, selection_id):
                controller.stop()
                return
            user_text = reply.message_str.strip()
            # 文本/图片选歌模式用文字指令翻页，不结束等待会话
            delta = parse_page_command(user_text)
            if delta is not None:
                await self.sender.step_selection_page(reply, selection_id, delta)
                return
            index, modes, error = parse_user_input(user_text)
            if error:
                await reply.send(reply.plain_result(error))
                return
            if index == 0:
                return
            controller.stop()
            if 1 <= index <= len(songs):
                await self.sender.finish_selection(
                    reply, player, songs[index - 1], selection_id, modes
                )

        try:
            await wait_for_reply(event, MusicSelectionFilter(selection_id))
        except TimeoutError:
            if self.sender.is_current_selection(event, selection_id):
                await event.send(event.plain_result("点歌超时！"))
        except Exception:
            logger.exception("Failed while waiting for a song choice")
        return replacement

    @filter.button_action()
    async def on_selection_button(self, event: AstrMessageEvent):
        await self.sender.handle_selection_button(event)

    @filter.command("查歌词", alias={"查看歌词"})
    async def query_lyrics(self, event: AstrMessageEvent, song_name: str):
        """查歌词 <歌名> [-歌手] [-音源]"""
        try:
            args = shlex.split(song_name)
        except ValueError:
            yield event.plain_result(
                "参数格式无效，请使用：查歌词 歌名 [-歌手] [-音源]"
            )
            return

        artist_parts = []
        requested_platform = ""
        while args and args[-1].startswith("-"):
            option = args.pop()[1:]
            if not option:
                continue
            if self.music_service.get_player(option):
                requested_platform = option
            else:
                artist_parts.insert(0, option)

        query = " ".join(args).strip()
        if not query:
            yield event.plain_result("请提供要查询的歌名")
            return
        if requested_platform and not self.music_service.get_player(requested_platform):
            yield event.plain_result(f"音源“{requested_platform}”不可用")
            return
        result = await self.music_service.find_lyrics(
            query, artist=" ".join(artist_parts), platform=requested_platform
        )
        if result.player is not None and result.best_song is not None:
            await self.sender.send_lyrics(event, result.player, result.best_song)
            return
        yield event.plain_result("未找到匹配的歌曲或歌词")

    @filter.llm_tool()
    async def query_lyrics_by_name(
        self,
        event: AstrMessageEvent,
        song_name: str,
        platform: str = "",
        artist: str = "",
    ):
        """根据歌名搜索歌词，可指定歌手和优先音源。

        Args:
            song_name(string): 歌曲名称或搜索关键词，可包含歌手名。
            platform(string): 优先使用的音源标识或显示名称；未找到匹配歌曲或歌词时，
                会按音源优先级尝试其他已启用音源。
            artist(string): 可选歌手名；填写后只接受歌手匹配的搜索结果。
        """
        requested_platform = platform.strip()
        if requested_platform and not self.music_service.get_player(requested_platform):
            return f"音源“{requested_platform}”不可用"
        result = await self.music_service.find_lyrics(
            song_name, artist=artist, platform=requested_platform
        )
        player, song = result.player, result.best_song
        if player is not None and song is not None:
            await self.sender.send_lyrics(event, player, song)
            return (
                f"音源：{player.platform.display_name}({player.platform.name})\n "
                f"歌曲：{song.name}\n"
                f"作者：{song.artists}\n"
                f"歌词：\n{song.lyrics}"
            )
        return "未找到匹配的歌曲或歌词"

    @filter.llm_tool()
    async def play_song_by_name(
        self,
        event: AstrMessageEvent,
        song_name: str,
        platform: str = "",
        artist: str = "",
        send_mode: str = "",
    ):
        """当用户想听歌时，根据歌名（可含歌手）搜索并播放音乐。

        Args:
            song_name(string): 歌曲名称或包含歌手的关键词
            platform(string): 音源标识或显示名称，例如 lx、内置音源。指定后仅使用该音源；留空时按音源优先级回退。
            artist(string): 可选的指定歌手。填写后只接受歌手匹配的结果。
            send_mode(string): 可选的本次发送方式，支持 native_card、ark_card、record_link、record_local、file_link、file_local、text, 默认留空使用用户自定义顺序。
        """
        if send_mode and send_mode not in {
            "native_card",
            "ark_card",
            "record_link",
            "record_local",
            "file_link",
            "file_local",
            "text",
        }:
            return f"不支持的发送方式：{send_mode}"
        # LLM 函数调用从模型决策到语音发出有数秒空窗，先给一条即时反馈，
        # 让用户知道请求已在处理，而不是机器人没反应。
        try:
            await event.send(
                event.plain_result(f"正在为你准备《{song_name}》，请稍候~")
            )
        except Exception:
            logger.debug("点歌进度提示发送失败")
        send_modes = [send_mode] if send_mode else self.cfg.send_config.send_modes
        if platform and not self.music_service.get_player(platform):
            return f"音源「{platform}」不可用；指定音源时不会自动回退"
        result = await self.music_service.search_songs(
            song_name, artist=artist, platform=platform, fallback=False
        )
        selected_song, selected_player = result.best_song, result.player

        if not selected_song or not selected_player:
            attempted = "、".join(result.attempted_sources) or "无可用音源"
            return (
                f"未找到与《{song_name}》"
                f"{f'（{artist}演唱）' if artist else ''}可靠匹配的歌曲；"
                f"已尝试音源：{attempted}"
            )

        platform_name = f"{selected_player.platform.display_name}（{selected_player.platform.name}）"
        sent, comment_sent = await self.sender.send_song(
            event, selected_player, selected_song, modes=send_modes
        )
        if not sent:
            return f"音源「{platform_name}」发送《{selected_song.name}》失败"
        if self.cfg.send_config.return_play_song_result and not comment_sent:
            author = selected_song.artists or "未知歌手"
            return (
                f"已通过音源「{platform_name}」发送《{selected_song.name} - {author}》"
            )
        event.stop_event()
