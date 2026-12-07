import traceback

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Image, Plain
from astrbot.api.star import Context, Star
from astrbot.core.config.astrbot_config import AstrBotConfig
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.utils.session_waiter import (
    SessionController,
    session_waiter,
)

from .core.config import PluginConfig
from .core.music_service import MusicService
from .core.platform import BaseMusicPlayer
from .core.public_api import MusicApi
from .core.sender import MusicSender
from .core.song_renderer import CardRenderer
from .core.utils import parse_user_input


class MusicPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.context = context
        self.cfg = PluginConfig(config, context)
        self.song_renderer = CardRenderer(self.cfg)
        self.music_service = MusicService(self.cfg)
        self.sender = MusicSender(
            self.cfg,
            self.context,
            self.song_renderer,
            self.music_service,
        )
        self.music_api = MusicApi(self.music_service, self.sender)
        self.trigger_routes: dict[str, tuple[BaseMusicPlayer, str | None]] = {}

    async def initialize(self) -> None:
        """Initialize music sources and command routes.

        Raises:
            BaseException: If initialization fails, after releasing resources.
        """
        try:
            await self.music_service.initialize()
            self.trigger_routes.clear()
            for player in self.music_service.players:
                for trigger in player.platform_cfg.trigger_words or []:
                    command, separator, source = trigger.partition(":")
                    command = command.strip().lower()
                    if not command:
                        continue
                    self.trigger_routes[command] = (
                        player,
                        source.strip() if separator and source.strip() else None,
                    )
            logger.debug(
                f"Registered music trigger words: {['点歌', *self.trigger_routes]}"
            )
        except BaseException:
            await self.terminate()
            raise

    @filter.on_platform_loaded()
    async def _on_platform_loaded(self) -> None:
        """Register QQ interaction handling before the platform starts."""
        self.sender.set_interaction_create()

    async def terminate(self) -> None:
        """Release music resources owned by the plugin."""
        try:
            await self.music_service.close()
        finally:
            self.trigger_routes.clear()

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("登录Q音", alias={"登录QQ音乐"})
    async def login_qqmusic(self, event: AstrMessageEvent):

        async def on_qr(image: bytes) -> None:
            await event.send(
                MessageChain([Plain("用QQ扫码登录:"), Image.fromBytes(image)])
            )

        async def on_message(message: str) -> None:
            await event.send(event.plain_result(message))

        try:
            await self.music_service.start_login("qqmusic", on_qr, on_message)
        finally:
            event.stop_event()

    @filter.command("点歌")
    async def search_song(self, event: AstrMessageEvent):
        """点歌 <歌手歌名>, 也可用命令：酷我点歌 QQ点歌..."""
        # 此函数仅用于注册显示命令
        pass

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_search_song(self, event: AstrMessageEvent):
        """根据音源触发词路由歌曲搜索，无需 @ 或 / 前缀。"""
        text = (event.message_str or "").strip()
        if not text:
            return
        cmd, _, arg = text.partition(" ")
        cmd = cmd.lower()
        if cmd != "点歌" and cmd not in self.trigger_routes:
            return
        if not arg:
            return
        is_generic_search = cmd == "点歌"
        route = None if is_generic_search else self.trigger_routes.get(cmd)
        player = route[0] if route else None
        source = route[1] if route else None
        if not self.music_service.players or (not is_generic_search and player is None):
            return
        song_name = arg.strip()
        if not song_name:
            yield event.plain_result("未指定歌名")
            return
        result = await self.music_service.search_songs(
            song_name,
            platform=player.platform.name if player else "",
            sub_source=source,
            limit=self.cfg.real_song_limit,
            fallback=is_generic_search,
            require_match=is_generic_search,
        )
        songs = result.songs
        player = result.player
        if not songs or player is None:
            attempted = "、".join(result.attempted_sources) or "无可用音源"
            yield event.plain_result(
                f"未找到可靠匹配歌曲：{song_name}\n已尝试音源：{attempted}"
            )
            return
        selected_player = player

        # 一律展示候选列表，等待用户选择；不支持「点歌 歌名 序号」直接出歌。
        selection_mode = await self.sender.send_song_selection(
            event=event, songs=songs, player=selected_player
        )

        if selection_mode == "button":
            event.stop_event()
            return
        if selection_mode not in {"image", "text"}:
            self.sender.clear_selection_context(event)
            event.stop_event()
            return

        @session_waiter(timeout=self.cfg.search_config.timeout)
        async def empty_mention_waiter(
            controller: SessionController, event: AstrMessageEvent
        ):
            arg = event.message_str.strip()
            arg_lower = arg.lower()
            waiter_command = arg_lower.partition(" ")[0]
            if waiter_command == "点歌" or waiter_command in self.trigger_routes:
                controller.stop()
                return
            # 解析输入格式
            index, modes, error = parse_user_input(arg)
            if error:
                await event.send(event.plain_result(error))
                return
            if index == 0:
                return
            if index < 1 or index > len(songs):
                controller.stop()
                return
            selected_song = songs[index - 1]
            controller.stop()
            await self.sender.send_song(
                event, selected_player, selected_song, modes=modes
            )

        try:
            await empty_mention_waiter(event)
        except TimeoutError as _:
            self.sender.clear_selection_context(event)
            yield event.plain_result("点歌超时！")
        except Exception as e:
            logger.error(traceback.format_exc())
            logger.error("点歌发生错误" + str(e))

        event.stop_event()
