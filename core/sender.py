import asyncio
import json
import uuid
from io import BytesIO
from pathlib import Path
from typing import Any

import botpy.message
from botpy.http import Route
from botpy.interaction import Interaction
from botpy.types.inline import (
    Action,
    Button,
    Keyboard,
    KeyboardRow,
    Permission,
    RenderData,
)
from botpy.types.message import KeyboardPayload, MarkdownPayload
from PIL import Image as PILImage

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent
from astrbot.core.message.components import Image, Plain, Record
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform.sources.qqofficial.qqofficial_message_event import (
    QQOfficialMessageEvent,
)
from astrbot.core.platform.sources.qqofficial.qqofficial_platform_adapter import (
    QQOfficialPlatformAdapter,
)
from astrbot.core.star.context import Context

from .config import SUPPORTED_SEND_MODES, PluginConfig
from .lyrics_renderer import LyricsRenderer
from .model import Song
from .music_service import MusicService
from .platform import BaseMusicPlayer
from .song_renderer import CardRenderer


class MusicSender:
    def __init__(
        self,
        config: PluginConfig,
        context: Context,
        lyrics_renderer: LyricsRenderer,
        song_renderer: CardRenderer,
        music_service: MusicService,
    ):
        """Create message presentation using the plugin's shared music service.

        Args:
            config: Plugin configuration.
            context: AstrBot context used for platform interactions.
            lyrics_renderer: Renderer for lyric images.
            song_renderer: Renderer for candidate menus.
            music_service: Service owned and managed by the plugin lifecycle.
        """
        self.cfg = config
        self.context = context
        self.lyrics_renderer = lyrics_renderer
        self.song_renderer = song_renderer
        self.music_service = music_service
        self._selection_message_ids: dict[str, str | int] = {}
        self._selection_contexts: dict[str, dict[str, Any]] = {}
        self._selection_context_ids: dict[str, str] = {}
        self._interaction_clients: set[int] = set()

    def set_interaction_create(self):
        """Register interaction intents and handlers for current QQ clients."""
        for platform in self.context.platform_manager.get_insts():
            if not isinstance(platform, QQOfficialPlatformAdapter):
                continue
            client = platform.get_client()
            client_id = id(client)
            if client_id in self._interaction_clients:
                continue
            intents = getattr(client, "intents", None)
            if isinstance(intents, int):
                client.intents = intents | (1 << 25) | (1 << 26)
            elif intents is not None:
                intents.interaction = True
            platform_intents = getattr(platform, "intents", None)
            if platform_intents is not None:
                platform_intents.interaction = True

            previous_handler = getattr(client, "on_interaction_create", None)

            async def on_interaction_create(
                interaction: Interaction,
                previous_handler=previous_handler,
            ):
                if await self.handle_interaction(interaction):
                    return
                if previous_handler is not None:
                    await previous_handler(interaction)

            setattr(client, "on_interaction_create", on_interaction_create)
            self._interaction_clients.add(client_id)

    @staticmethod
    def _format_time(duration_ms):
        duration = duration_ms // 1000

        hours = duration // 3600
        minutes = (duration % 3600) // 60
        seconds = duration % 60

        if hours > 0:
            return f"{hours}:{minutes:02d}:{seconds:02d}"
        else:
            return f"{minutes:02d}:{seconds:02d}"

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
    def _make_selection_key(event: AstrMessageEvent) -> str:
        return f"{event.unified_msg_origin}:{event.get_sender_id()}"

    def clear_selection_context(self, event: AstrMessageEvent) -> None:
        """Remove the active selection context for an event.

        Args:
            event: The event whose song selection has finished.
        """
        selection_key = self._make_selection_key(event)
        selection_id = self._selection_context_ids.pop(selection_key, None)
        if selection_id:
            self._selection_contexts.pop(selection_id, None)

    async def _recall_selection_message(self, event: AstrMessageEvent) -> None:
        key = self._make_selection_key(event)
        message_id = self._selection_message_ids.pop(key, None)
        if message_id is None or not isinstance(event, QQOfficialMessageEvent):
            return

        try:
            await self._recall_qqofficial_message(event, str(message_id))
        except Exception as e:
            logger.warning(f"Failed to recall song selection message: {e}")

    async def handle_interaction(self, interaction: Any) -> bool:
        resolved = getattr(getattr(interaction, "data", None), "resolved", None)
        if not getattr(resolved, "button_id", "").startswith("music_song_selection_"):
            return False

        button_data = getattr(resolved, "button_data", "") or ""
        try:
            payload = json.loads(button_data)
        except (json.JSONDecodeError, TypeError):
            return True
        if not isinstance(payload, dict):
            return True

        selection_id = str(payload.get("selection_id") or "")
        try:
            index = int(payload.get("index"))  # type: ignore
        except (TypeError, ValueError):
            return True
        context = self._selection_contexts.get(selection_id)
        # 3 = 重复操作：选歌已处理或已过期
        if context is None or context.get("handled"):
            await interaction._api.on_interaction_result(interaction.id, 3)
            return True

        event = context["event"]
        selection_key = self._make_selection_key(event)
        if self._selection_context_ids.get(selection_key) != selection_id:
            await interaction._api.on_interaction_result(interaction.id, 3)
            return True

        context["handled"] = True
        songs = context["songs"]
        if index < 1 or index > len(songs):
            return True
        self.clear_selection_context(event)
        await interaction._api.on_interaction_result(interaction.id, 0)
        asyncio.create_task(
            self.send_song(
                event,
                context["player"],
                songs[index - 1],
            )
        )
        return True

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
        for cover_url in dict.fromkeys(cover_urls):
            try:
                data = await player.download_cover(cover_url)
                if not data:
                    continue
                image = PILImage.open(BytesIO(data)).convert("RGB")
                cover_map[cover_url] = image
            except Exception as e:
                logger.warning(f"封面下载失败: {cover_url}, {e}")
        return cover_map

    async def send_selection(self, event: AstrMessageEvent, text: str) -> None:
        """Send and track a text selection message for later recall.

        Args:
            event: Message event receiving the selection.
            text: Complete selection prompt and candidate list.
        """
        message_id: str | int | None = None
        if isinstance(event, QQOfficialMessageEvent):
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

        if message_id is not None:
            self._selection_message_ids[self._make_selection_key(event)] = message_id

    async def _send_song_selection_text(
        self,
        event: AstrMessageEvent,
        songs: list[Song],
        player: BaseMusicPlayer,
    ) -> None:
        lins = [f"【{player.platform.display_name}】"]
        for index, song in enumerate(songs):
            lins.append(f"{index + 1}. {song.name} - {song.artists or ''}")
        msg = "\n".join(lins)
        await self.send_selection(event, msg)

    async def _send_song_selection_button(
        self,
        event: QQOfficialMessageEvent,
        songs: list[Song],
        player: BaseMusicPlayer,
    ) -> str | None:
        self.set_interaction_create()
        selection_id = uuid.uuid4().hex
        selection_context = {
            "event": event,
            "songs": songs,
            "player": player,
            "handled": False,
        }
        self._selection_contexts[selection_id] = selection_context
        self._selection_context_ids[self._make_selection_key(event)] = selection_id

        buttons = []
        for index, song in enumerate(songs, 1):
            song_info = f"{song.name} - {song.artists}"
            button_data = json.dumps(
                {"selection_id": selection_id, "index": index},
                ensure_ascii=False,
                separators=(",", ":"),
            )
            buttons.append(
                Button(
                    id=f"music_song_selection_{index}",
                    render_data=RenderData(
                        label=f"{index}. {song_info}",
                        visited_label=f"正在发送“{song_info}”...",
                        style=1,
                    ),
                    action=Action(
                        type=1,
                        permission=Permission(
                            type=0,
                            specify_role_ids=[],
                            specify_user_ids=[event.get_sender_id()],
                        ),
                        click_limit=1,
                        data=button_data,
                        at_bot_show_channel_list=False,
                    ),
                )
            )

        keyboard = Keyboard(rows=[KeyboardRow(buttons=[button]) for button in buttons])
        title = f"【{player.platform.display_name}】"
        markdown = MarkdownPayload(content=f"### {title}请选歌：")
        keyboard_payload = KeyboardPayload(content=keyboard)
        source = event.message_obj.raw_message
        result = None

        if isinstance(source, botpy.message.GroupMessage):
            result = await event.bot.api.post_group_message(
                group_openid=source.group_openid,  # type: ignore
                msg_type=2,
                markdown=markdown,
                keyboard=keyboard_payload,  # type: ignore[arg-type]
                msg_id=source.id,
            )
        elif isinstance(source, botpy.message.C2CMessage):
            result = await event.post_c2c_message(
                openid=source.author.user_openid,
                msg_type=2,
                markdown=markdown,
                keyboard=keyboard_payload,  # type: ignore[arg-type]
                msg_id=source.id,
            )
        elif isinstance(source, botpy.message.DirectMessage):
            result = await event.bot.api.post_dms(
                guild_id=source.guild_id,
                markdown=markdown,
                keyboard=keyboard_payload,  # type: ignore[arg-type]
                msg_id=source.id,
            )
        elif isinstance(source, botpy.message.Message):
            result = await event.bot.api.post_message(
                channel_id=source.channel_id,
                markdown=markdown,
                keyboard=keyboard_payload,  # type: ignore[arg-type]
                msg_id=source.id,
            )
        else:
            raise ValueError(f"Unsupported QQ message type: {type(source).__name__}")

        if result is None:
            raise RuntimeError("QQ API returned no message for song selection")
        message_id = (
            result.get("id")
            if isinstance(result, dict)
            else getattr(result, "id", None)
        )
        if message_id is None:
            raise RuntimeError("QQ API response has no message ID")
        key = self._make_selection_key(event)
        self._selection_message_ids[key] = message_id
        return str(message_id)

    async def _send_song_selection_image(
        self,
        event: AstrMessageEvent,
        songs: list[Song],
        player: BaseMusicPlayer | None = None,
    ) -> str | int | None:
        song_items = []
        cover_urls: list[str] = []
        for song in songs:
            if player and (not song.cover_url or not song.audio_url):
                song = await player.fetch_extra(song)
            song_items.append(song)
            if song.cover_url:
                cover_urls.append(song.cover_url)

        cover_map = await self._build_cover_map(player, cover_urls) if player else {}
        image_bytes = await self.song_renderer.render_song_list_image(
            song_items, cover_map
        )

        if isinstance(event, QQOfficialMessageEvent):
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

        if message_id is not None:
            key = self._make_selection_key(event)
            self._selection_message_ids[key] = message_id
        return message_id

    async def send_song_selection(
        self,
        event: AstrMessageEvent,
        songs: list[Song],
        player: BaseMusicPlayer,
    ) -> str | None:
        for mode in self.cfg.real_select_modes:
            try:
                if mode == "button":
                    if not isinstance(event, QQOfficialMessageEvent):
                        continue
                    await self._send_song_selection_button(event, songs, player)
                    return mode
                if mode == "image":
                    await self._send_song_selection_image(
                        event=event, songs=songs, player=player
                    )
                    return mode
                if mode == "text":
                    await self._send_song_selection_text(event, songs, player)
                    return mode
                if mode != "single":
                    logger.warning(f"Unknown song selection mode: {mode}")
            except Exception as e:
                logger.warning(f"Song selection mode '{mode}' failed: {e}")

        logger.error("All configured song selection modes failed")
        return None

    async def _send_record_local(
        self, event: AstrMessageEvent, file_path: Path
    ) -> bool:
        try:
            seg = Record.fromFileSystem(str(file_path.resolve()))
            await event.send(event.chain_result([seg]))
            return True
        except Exception as e:
            logger.error(f"Local voice send failed: {e}")
            return False

    async def _send_text(self, event: AstrMessageEvent, audio_url: str) -> bool:
        """发文本"""
        try:
            await event.send(event.plain_result(audio_url))
            return True
        except Exception as e:
            logger.error(f"文本模式发送歌曲失败: {e}")
            return False

    async def send_lyrics(
        self, event: AstrMessageEvent, player: BaseMusicPlayer, song: Song
    ) -> bool:
        """发歌词"""
        if not song.lyrics:
            await player.fetch_lyrics(song)
        if song.lyrics:
            await player.resolve_lyrics(song)
        if not song.lyrics:
            logger.error(f"【{song.name}】歌词获取失败")
            return False
        try:
            image = self.lyrics_renderer.draw_lyrics(song.lyrics)
            await event.send(MessageChain(chain=[Image.fromBytes(image)]))
            return True
        except Exception as e:
            logger.error(f"【{song.name}】歌词渲染/发送失败: {e}")
            return False

    @staticmethod
    def _is_mode_supported(mode: str) -> bool:
        """Whether the official QQ bot adapter can send this mode."""
        return mode in SUPPORTED_SEND_MODES

    async def send_song(
        self,
        event: AstrMessageEvent,
        player: BaseMusicPlayer,
        song: Song,
        modes: list[str] | None = None,
    ) -> bool:
        target_modes = modes or self.cfg.real_send_modes
        needs_audio = any(mode != "text" for mode in target_modes)

        if not song.audio_url or not song.cover_url:
            song = await player.fetch_extra(song)

        if needs_audio and not song.audio_url and target_modes:
            await event.send(event.plain_result(f"【{song.name}】音频获取失败"))
            return False

        logger.debug(
            f"{event.get_sender_name()}（{event.get_sender_id()}）点歌："
            f"{player.platform.display_name} -> {song.name}_{song.artists}"
            f"音频链接：{song.audio_url}, 封面链接：{song.cover_url}"
        )
        sent = False
        target_modes = modes if modes is not None else self.cfg.real_send_modes

        for mode in target_modes:
            if not self._is_mode_supported(mode):
                logger.debug(f"{mode} 不支持，跳过")
                continue

            try:
                if mode == "record_local":
                    file_path = await player.download_audio(song, quality="standard")
                    if not file_path:
                        logger.error(f"【{song.name}】下载失败")
                        ok = False
                    else:
                        ok = await self._send_record_local(event, file_path)
                elif mode == "text":
                    ok = bool(song.audio_url) and await self._send_text(
                        event, song.audio_url
                    )
                else:
                    continue
            except Exception as e:
                logger.error(f"{mode} 发送异常: {e}")
                ok = False

            if ok:
                logger.debug(f"{mode} 发送成功")
                sent = True
                break
            logger.debug(f"{mode} 发送失败，尝试下一种")

        if not sent:
            await event.send(event.plain_result("歌曲发送失败"))
            return False

        self.clear_selection_context(event)
        if self.cfg.search_config.recall_select:
            await self._recall_selection_message(event)
        return True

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
            name: Ignored; kept for API compatibility.
            artist: Ignored; kept for API compatibility.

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

        for mode in self.cfg.real_send_modes:
            if not self._is_mode_supported(mode):
                logger.debug(f"{mode} is unsupported on this platform; skipping")
                continue
            try:
                if mode == "record_local" and file_path is not None:
                    sent = await self._send_record_local(event, file_path)
                elif mode == "text" and audio_url:
                    sent = await self._send_text(event, audio_url)
                else:
                    continue
            except Exception as exc:
                logger.error(f"{mode} audio send failed: {exc}")
                sent = False
            if sent:
                logger.debug(f"{mode} audio send succeeded")
                if self.cfg.search_config.recall_select:
                    await self._recall_selection_message(event)
                return True

        await event.send(event.plain_result("音频发送失败"))
        return False
