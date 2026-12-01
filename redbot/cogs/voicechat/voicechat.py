import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

import aiohttp
import discord

from redbot.core import Config, commands
from redbot.core.data_manager import cog_data_path

from .services import CharacterEngine, ServiceError, WorkerClient
from .session import MAX_SESSIONS, SessionError, SessionManager
from .settings import SettingsError, initialize, read_settings


NOTICE = (
    "음성 대화 수신을 시작합니다. 이 채널의 발화는 STT 서버로 전송됩니다. "
    "최근 2분 안의 전사 최대 20개를 임시 화자 표시·시각과 함께 메모리에 보관합니다. "
    "호출문이 감지되면 이 대화와 캐릭터 설정을 OpenAI에 보내고, "
    "답변과 감정은 TTS 서버에 보내 음성으로 재생합니다. "
    "관리자는 voicechat stop 명령으로 중지할 수 있습니다."
)


@dataclass(frozen=True)
class Services:
    stt: WorkerClient
    tts: WorkerClient
    engine: CharacterEngine


async def _connect(channel, on_utterance):
    # The transport is an independently packaged feature and is needed only at start.
    from .transport import connect_voice

    async def receive(user_id: int, pcm: bytes):
        me = channel.guild.me
        if me and me.voice and me.voice.channel == channel and user_id != me.id:
            await on_utterance(user_id, pcm)

    return await connect_voice(channel, receive)


class VoiceChat(commands.Cog):
    """허용된 서버에서 음성을 전사하고 캐릭터 호출에 답합니다."""

    def __init__(self, bot):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=5986147602, force_registration=True)
        self.config.register_global(
            allowed_guilds=[], budget={"month": "", "used": 0, "limit": 300}
        )
        self._allowed = set()
        self._permissions_lock = asyncio.Lock()
        self._pending = {}
        self._sessions = SessionManager(
            self._allowed.__contains__,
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

    async def cog_unload(self):
        self._allowed.clear()
        for cancelled in self._pending.values():
            cancelled.set()
        try:
            await self._sessions.close()
        finally:
            if self._http:
                await self._http.close()

    async def red_delete_data_for_user(self, **kwargs):
        """The cog stores guild permissions and aggregate usage on disk."""

    async def _reserve_request(self):
        # Reserve before sending, including when a response times out or is cancelled.
        async with self.config.budget() as budget:
            month = datetime.now(timezone.utc).strftime("%Y-%m")
            if month < budget["month"]:
                return False
            if month != budget["month"]:
                budget.update(month=month, used=0)
            if budget["used"] >= budget["limit"]:
                return False
            budget["used"] += 1
        return True

    async def _can_process(self, channel):
        guild = channel.guild
        if await self.bot.cog_disabled_in_guild(self, guild):
            return False
        me = guild.me
        return bool(me and me.voice and me.voice.channel == channel)

    async def _services(self, settings):
        tokens = await self.bot.get_shared_api_tokens("voicechat")
        if not all(tokens.get(k) for k in ("stt_token", "tts_token", "openai_key")):
            raise SettingsError("봇 오너가 voicechat의 STT·TTS 토큰과 OpenAI 키를 설정해야 합니다.")
        return Services(
            WorkerClient(self._http, settings.stt_url, tokens["stt_token"]),
            WorkerClient(self._http, settings.tts_url, tokens["tts_token"]),
            CharacterEngine(self._http, tokens["openai_key"], settings.model),
        )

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
        """음성 대화 수신과 인스턴스별 허용 서버를 관리합니다."""

    @voicechat.command()
    @commands.is_owner()
    async def allow(self, ctx, guild_id: int):
        """지정한 서버 ID에 수신 시작을 허용합니다."""
        await self._require_owner(ctx)
        if not 0 < guild_id < 2**64:
            return await ctx.send("유효한 서버 ID를 입력하세요.")
        async with self._permissions_lock:
            allowed = self._allowed | {guild_id}
            await self.config.allowed_guilds.set(sorted(allowed))
            self._allowed.add(guild_id)
        await ctx.send(f"서버 {guild_id}에서 음성 대화를 시작할 수 있습니다.")

    @voicechat.command()
    @commands.is_owner()
    async def revoke(self, ctx, guild_id: int):
        """허용을 회수하고 연결 중이거나 처리 중인 음성 대화를 종료합니다."""
        await self._require_owner(ctx)
        async with self._permissions_lock:
            self._allowed.discard(guild_id)
            self._cancel_start(guild_id)
            stopping = asyncio.create_task(self._sessions.stop(guild_id))
            try:
                await self.config.allowed_guilds.set(sorted(self._allowed))
            finally:
                try:
                    await stopping
                    disconnected = True
                except SessionError:
                    disconnected = False
        if disconnected:
            await ctx.send(f"서버 {guild_id}의 수신 허용을 회수했습니다.")
        else:
            await ctx.send(f"서버 {guild_id}의 허용을 회수했습니다. 음성 연결 해제에 실패해 revoke를 다시 실행해야 합니다.")

    @voicechat.command()
    @commands.is_owner()
    async def limit(self, ctx, requests: Optional[int] = None):
        """이번 UTC 월의 GPT 요청 사용량을 보거나 인스턴스 상한을 바꿉니다."""
        await self._require_owner(ctx)
        if requests is not None and not 0 <= requests <= 20_000:
            return await ctx.send("월 요청 한도는 0~20000회로 지정하세요.")
        async with self.config.budget() as budget:
            if requests is not None:
                budget["limit"] = requests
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
        if guild_id not in self._allowed:
            return await ctx.send("봇 오너가 이 서버의 수신을 허용해야 합니다.")
        channel = getattr(ctx.author.voice, "channel", None)
        if not isinstance(channel, discord.VoiceChannel):
            return await ctx.send("먼저 일반 음성 채널에 입장하세요.")
        if (
            guild_id in self._pending
            or self._sessions.active_channel(guild_id)
            or ctx.guild.voice_client
        ):
            return await ctx.send("이 서버에 진행 중인 음성 연결이 있습니다.")
        if len(self._occupied_guilds()) >= MAX_SESSIONS:
            return await ctx.send("이 인스턴스의 음성 연결 슬롯을 모두 사용 중입니다.")

        cancelled = self._pending[guild_id] = asyncio.Event()
        try:
            settings = await asyncio.to_thread(read_settings, self.directory)
            services = await self._services(settings)
            if cancelled.is_set():
                return
            await services.stt.health()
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
            await self._sessions.start(channel, settings.names, settings.character, services)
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
    async def on_voice_state_update(self, member, before, after):
        if member != member.guild.me or before.channel == after.channel:
            return
        expected = self._sessions.active_channel(member.guild.id)
        if expected is not None and after.channel != expected:
            await self._stop(member.guild.id)

    @commands.Cog.listener()
    async def on_guild_unavailable(self, guild):
        await self._stop(guild.id)

    @commands.Cog.listener()
    async def on_guild_remove(self, guild):
        await self._stop(guild.id)

    @commands.Cog.listener()
    async def on_command_completion(self, ctx):
        if ctx.command.qualified_name not in {"command disablecog", "command defaultdisablecog"}:
            return
        for guild_id in self._occupied_guilds():
            if await self.bot.cog_disabled_in_guild_raw(self.qualified_name, guild_id):
                await self._stop(guild_id)

    @commands.Cog.listener()
    async def on_disconnect(self):
        await asyncio.gather(*(self._stop(guild_id) for guild_id in self._occupied_guilds()))
