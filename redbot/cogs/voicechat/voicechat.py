import asyncio
import logging
from datetime import datetime, timezone
from typing import Optional

import aiohttp
import discord

from redbot.core import Config, commands
from redbot.core.data_manager import cog_data_path

from .services import ServiceError
from .session import MAX_SESSIONS, SessionError, SessionManager
from .settings import SettingsError, build_clients, initialize, read_settings
from .text import TextMentions


log = logging.getLogger("red.cogs.voicechat")

NOTICE = (
    "음성 대화 수신을 시작하려고 합니다. 연결되면 이 채널의 발화는 STT 서버로 전송됩니다. "
    "최근 2분 안의 전사 최대 20개를 임시 화자 표시·시각과 함께 메모리에 보관합니다. "
    "호출문이 감지되면 이 대화와 캐릭터 설정을 OpenAI에 보내고, "
    "답변과 감정은 TTS 서버에 보내며, CLOVA 백엔드 사용 시 NAVER Cloud CLOVA Dubbing에도 전송됩니다. "
    "관리자는 voicechat stop 명령으로 중지할 수 있습니다."
)


async def _finish_before_cancellation(operation):
    # 취소가 반복돼도 이미 시작한 저장·정리가 끝난 뒤 호출자에게 취소를 전달한다.
    task = asyncio.ensure_future(operation)
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            try:
                await asyncio.wait({task})
            except asyncio.CancelledError:
                continue
        if not task.cancelled() and (error := task.exception()) is not None:
            log.error("호출자가 취소된 뒤 작업을 마치지 못했습니다 (%s)", type(error).__name__)
        raise


async def _connect(channel, on_utterance):
    # 별도로 배포하는 음성 전송 모듈은 수신을 시작할 때 불러온다.
    from .transport import connect_voice

    async def receive(user_id: int, pcm: bytes):
        me = channel.guild.me
        if me and me.voice and me.voice.channel == channel and user_id != me.id:
            await on_utterance(user_id, pcm)

    return await connect_voice(channel, receive)


class VoiceChat(commands.Cog):
    """허용된 서버에서 텍스트 멘션과 음성 호출에 캐릭터로 답합니다."""

    def __init__(self, bot):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=5986147602, force_registration=True)
        self.config.register_global(
            allowed_guilds=[], budget={"month": "", "used": 0, "limit": 300}
        )
        self._allowed = set()
        self._permissions_lock = asyncio.Lock()
        self._closing = False
        self._pending = {}
        self._text = TextMentions(self)
        self._sessions = SessionManager(
            self._is_allowed,
            _connect,
            self._reserve_request,
            can_process=self._can_process,
        )
        self._http = None

    async def cog_load(self):
        self.directory = cog_data_path(self)
        await asyncio.to_thread(initialize, self.directory)
        self._allowed.update(await self.config.allowed_guilds())
        self._http = aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(limit=8),
            cookie_jar=aiohttp.DummyCookieJar(),
            auto_decompress=False,
        )

    def _is_allowed(self, guild_id):
        return not self._closing and guild_id in self._allowed

    async def cog_unload(self):
        self._closing = True
        text_tasks = self._text.forget()
        for cancelled in self._pending.values():
            cancelled.set()
        await _finish_before_cancellation(self._close_resources(text_tasks))

    async def _close_resources(self, text_tasks):
        try:
            await asyncio.gather(*text_tasks, return_exceptions=True)
            await self._sessions.close()
        finally:
            async with self._permissions_lock:
                self._allowed.clear()
            if self._http:
                await self._http.close()

    async def red_delete_data_for_user(self, *, user_id, **kwargs):
        """참여자의 말이나 그 내용을 인용한 답변이 남을 수 있는 텍스트 문맥을 지운다."""
        tasks = self._text.forget(user_id=user_id)
        if tasks:
            await _finish_before_cancellation(asyncio.gather(*tasks, return_exceptions=True))

    async def _reserve_request(self):
        # 응답 시간 초과나 취소도 사용량에 포함되도록 요청을 보내기 전에 사용 횟수를 올린다.
        group = self.config.budget
        async with group.get_lock():
            budget = await group()
            month = datetime.now(timezone.utc).strftime("%Y-%m")
            if month < budget["month"]:
                return False
            new_month = month != budget["month"]
            if new_month:
                budget.update(month=month, used=0)
            reserved = budget["used"] < budget["limit"]
            if reserved:
                budget["used"] += 1
            if new_month or reserved:
                await _finish_before_cancellation(group.set(budget))
            return reserved

    async def _can_process(self, channel):
        guild = channel.guild
        if await self.bot.cog_disabled_in_guild(self, guild):
            return False
        me = guild.me
        return bool(me and me.voice and me.voice.channel == channel)

    async def _services(self, settings):
        return await asyncio.to_thread(build_clients, settings, self._http)

    async def _require_owner(self, ctx):
        if not await self.bot.is_owner(ctx.author):
            raise commands.CheckFailure("봇 오너 전용 명령입니다.")

    def _occupied_guilds(self):
        return self._pending.keys() | self._sessions.sessions.keys()

    def _cancel_start(self, guild_id):
        if event := self._pending.get(guild_id):
            event.set()

    async def _stop(self, guild_id):
        self._cancel_start(guild_id)
        return await self._sessions.stop(guild_id)

    @commands.group()
    async def voicechat(self, ctx):
        """캐릭터 대화 허용 서버, 요청 한도와 음성 연결을 관리합니다."""

    @voicechat.command()
    @commands.is_owner()
    async def allow(self, ctx, guild_id: int):
        """지정한 서버에서 텍스트 멘션과 음성 수신 시작을 허용합니다."""
        await self._require_owner(ctx)
        if not 0 < guild_id < 2**64:
            return await ctx.send("유효한 서버 ID를 입력하세요.")
        async with self._permissions_lock:
            if self._closing:
                raise commands.CheckFailure("음성 대화 기능을 다시 불러오는 중입니다.")

            async def save_allowance():
                await self.config.allowed_guilds.set(sorted(self._allowed | {guild_id}))
                self._allowed.add(guild_id)

            await _finish_before_cancellation(save_allowance())
        await ctx.send(f"서버 {guild_id}에서 텍스트 멘션과 음성 대화를 허용했습니다.")

    @voicechat.command()
    @commands.is_owner()
    async def revoke(self, ctx, guild_id: int):
        """지정한 서버의 허용을 회수하고 텍스트 및 음성 대화를 종료합니다."""
        await self._require_owner(ctx)
        stopping = None
        saved = disconnected = False
        try:
            async with self._permissions_lock:
                if self._closing:
                    raise commands.CheckFailure("음성 대화 기능을 다시 불러오는 중입니다.")
                self._allowed.discard(guild_id)
                self._text.forget(guild_id)
                self._cancel_start(guild_id)
                stopping = asyncio.create_task(self._sessions.stop(guild_id))
                try:
                    await _finish_before_cancellation(
                        self.config.allowed_guilds.set(sorted(self._allowed))
                    )
                    saved = True
                except Exception as exc:
                    log.error("서버 허용 회수 저장 실패 (%s)", type(exc).__name__)
        finally:
            # Discord 연결 해제는 느릴 수 있으므로 다른 서버의 허용 목록 변경을 막지 않는다.
            if stopping is not None:
                try:
                    await stopping
                    disconnected = True
                except SessionError:
                    pass
        message = f"서버 {guild_id}의 수신 허용을 회수했습니다."
        if not saved:
            message += " 허용 목록 저장에 실패했습니다. 재시작 전에 revoke를 다시 실행하세요."
        if not disconnected:
            message += " 음성 연결 해제에 실패했습니다. revoke로 해제를 다시 시도하세요."
        await ctx.send(message)

    @voicechat.command()
    @commands.is_owner()
    async def limit(self, ctx, requests: Optional[int] = None):
        """이번 UTC 월의 GPT 요청 사용량을 보거나 인스턴스 상한을 바꿉니다."""
        await self._require_owner(ctx)
        if requests is not None and not 0 <= requests <= 20_000:
            return await ctx.send("월 요청 한도는 0~20000회로 지정하세요.")
        group = self.config.budget
        async with group.get_lock():
            budget = await group()
            if requests is not None and requests != budget["limit"]:
                budget["limit"] = requests
                await _finish_before_cancellation(group.set(budget))
            month = datetime.now(timezone.utc).strftime("%Y-%m")
            used = budget["used"] if budget["month"] == month else 0
            count = budget["limit"]
        await ctx.send(f"{month} UTC · 이 인스턴스의 GPT 요청 {used}/{count}회")

    @voicechat.command()
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    async def start(self, ctx):
        """현재 음성 채널에 전송 범위를 알린 뒤 수신을 시작합니다."""
        guild_id = ctx.guild.id
        if not self._is_allowed(guild_id):
            return await ctx.send("봇 오너가 이 서버의 수신을 허용해야 합니다.")
        channel = getattr(ctx.author.voice, "channel", None)
        if not isinstance(channel, discord.VoiceChannel):
            return await ctx.send("먼저 일반 음성 채널에 입장하세요.")
        # 입장과 퇴장이 모두 실패하면 핸들 없이 길드 클라이언트만 남을 수 있다.
        # 전송 모듈이 자기 클라이언트를 정리하고 다른 음성 연결의 소유권을 확인한다.
        if guild_id in self._pending or self._sessions.active_channel(guild_id):
            return await ctx.send("이 서버에 진행 중인 음성 연결이 있습니다.")
        if len(self._occupied_guilds()) >= MAX_SESSIONS:
            return await ctx.send("이 인스턴스의 음성 연결 슬롯을 모두 사용 중입니다.")

        previous_voice_state = (
            ctx.guild.me.voice if ctx.guild.voice_client is not None and ctx.guild.me else None
        )
        cancelled = self._pending[guild_id] = asyncio.Event()
        try:
            settings = await asyncio.to_thread(read_settings, self.directory)
            services = await self._services(settings)
            if cancelled.is_set():
                return
            await services.stt.health()
            if cancelled.is_set():
                return
            await services.tts.health()
            if cancelled.is_set() or getattr(ctx.author.voice, "channel", None) != channel:
                return
            await channel.send(NOTICE, allowed_mentions=discord.AllowedMentions.none())
            disabled = await self.bot.cog_disabled_in_guild(self, ctx.guild)
            if (
                disabled
                or cancelled.is_set()
                or getattr(ctx.author.voice, "channel", None) != channel
            ):
                return
            await self._sessions.start(
                channel,
                settings.names,
                settings.character,
                services,
                previous_voice_state=previous_voice_state,
            )
        except SettingsError as exc:
            return await ctx.send(str(exc))
        except (ServiceError, ValueError):
            return await ctx.send("STT·TTS 주소, 인증 토큰, 모델 설정과 워커 상태를 확인하세요.")
        except discord.Forbidden:
            return await ctx.send("음성 채널 채팅에 전송 안내를 게시하거나 연결할 권한이 없습니다.")
        except (
            SessionError,
            discord.HTTPException,
            discord.ClientException,
            ImportError,
            TimeoutError,
        ):
            return await ctx.send("수신을 시작할 수 없습니다. 연결 슬롯, 음성 전송 모듈과 채널 권한을 확인하세요.")
        finally:
            self._pending.pop(guild_id, None)
        await ctx.send(f"{channel.mention}에서 듣고 있습니다.")

    @voicechat.command()
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    async def stop(self, ctx):
        """이 서버의 음성 수신을 중지하고 채널의 대화 기억을 지웁니다."""
        try:
            await self._stop(ctx.guild.id)
        except SessionError:
            return await ctx.send("수신을 차단했습니다. 음성 연결 해제에 실패해 stop을 다시 실행해야 합니다.")
        await ctx.send("이 서버의 음성 대화 수신을 중지했습니다.")

    @commands.Cog.listener()
    async def on_unhandled_message(self, ctx):
        await self._text.handle(ctx.message)

    @commands.Cog.listener("on_thread_join")
    @commands.Cog.listener("on_thread_remove")
    @commands.Cog.listener("on_thread_delete")
    async def on_thread_membership_change(self, thread):
        self._text.forget(thread.guild.id, channel_id=thread.id)

    @commands.Cog.listener()
    async def on_raw_thread_member_remove(self, payload):
        # 작성자가 스레드 멤버 캐시에 없을 때도 Discord의 퇴장 이벤트를 처리한다.
        self._text.thread_members_removed(payload)

    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        if member != member.guild.me or before.channel == after.channel:
            return
        if self._sessions.should_stop_for_voice_state(member.guild.id, after):
            await self._stop(member.guild.id)

    @commands.Cog.listener()
    async def on_guild_unavailable(self, guild):
        self._text.forget(guild.id)
        await self._stop(guild.id)

    @commands.Cog.listener()
    async def on_guild_remove(self, guild):
        self._text.forget(guild.id)
        await self._stop(guild.id)

    @commands.Cog.listener()
    async def on_command_completion(self, ctx):
        if ctx.command.qualified_name not in {"command disablecog", "command defaultdisablecog"}:
            return
        for guild_id in self._occupied_guilds() | {guild for guild, _ in self._text.channels}:
            if await self.bot.cog_disabled_in_guild_raw(self.qualified_name, guild_id):
                self._text.forget(guild_id)
                await self._stop(guild_id)

    @commands.Cog.listener()
    async def on_disconnect(self):
        self._text.forget()
        await asyncio.gather(*(self._stop(guild_id) for guild_id in self._occupied_guilds()))
