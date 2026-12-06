import asyncio
import io
import logging
import re
import sqlite3
from functools import partial
from typing import Optional
from uuid import uuid4

import aiohttp
import discord
from yarl import URL

from redbot.core import Config, commands, data_manager
from redbot.core.data_manager import cog_data_path
from redbot.core.utils.chat_formatting import pagify

from .budget import BudgetError, BudgetLedger, budget_directory
from .budget_admin import budget_report, format_budget
from .character_directory import CharacterDirectory
from .names import name_report, spoken_names
from .services import ServiceError, request_trace_config
from .session import MAX_SESSIONS, SessionError, SessionManager
from .settings import (
    MAX_FILE_BYTES,
    SettingsError,
    build_clients,
    initialize,
    read_budget_group,
    read_settings,
)
from .text import TextMentions


log = logging.getLogger("red.cogs.voicechat")

NOTICE = (
    "음성 대화 수신을 시작하려고 합니다. 연결되면 이 채널의 발화는 STT 서버로 전송됩니다. "
    "최근 2분 안의 전사 최대 20개를 임시 화자 표시·시각과 함께 메모리에 보관합니다. "
    "호출문이나 이름 뒤에 아·야를 붙인 단독 호격이 감지되면 이 대화와 캐릭터 설정을 OpenAI에 보내고, "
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


async def _read_attachment(
    session: aiohttp.ClientSession, attachment: discord.Attachment
) -> bytes:
    # Discord가 제공한 서명 URL의 인코딩을 유지하고 다른 호스트로 이동하지 않는다.
    try:
        url = URL(attachment.url, encoded=True)
    except ValueError:
        raise SettingsError("Discord 첨부 파일 주소를 확인하세요.") from None
    if url.scheme != "https" or url.raw_authority != "cdn.discordapp.com":
        raise SettingsError("Discord 첨부 파일 주소를 확인하세요.")
    async with session.get(
        url,
        headers={"Accept-Encoding": "identity"},
        timeout=aiohttp.ClientTimeout(total=15),
        allow_redirects=False,
    ) as response:
        if (
            response.status != 200
            or response.headers.get("Content-Encoding", "identity").lower() != "identity"
        ):
            raise SettingsError("Discord에서 첨부 파일을 받을 수 없습니다. 파일을 다시 첨부하세요.")
        declared = response.headers.get("Content-Length")
        if declared is not None and declared != str(attachment.size):
            raise SettingsError("첨부 파일의 실제 크기가 Discord에 표시된 크기와 다릅니다.")
        limit = min(attachment.size, MAX_FILE_BYTES)
        body = bytearray()
        async for chunk in response.content.iter_chunked(4096):
            if len(body) + len(chunk) > limit:
                raise SettingsError("첨부 파일의 실제 크기가 Discord에 표시된 크기와 다릅니다.")
            body.extend(chunk)
        if len(body) != attachment.size:
            raise SettingsError("첨부 파일의 실제 크기가 Discord에 표시된 크기와 다릅니다.")
    return bytes(body)


class VoiceChat(commands.Cog):
    """허용된 서버에서 텍스트 멘션과 음성 호출에 캐릭터로 답합니다."""

    def __init__(self, bot):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=5986147602, force_registration=True)
        self.config.register_global(
            allowed_guilds=[], budget={"month": "", "used": 0, "limit": 300}, budget_identity={}
        )
        self._allowed = set()
        self._permissions_lock = asyncio.Lock()
        self._character_write_lock = asyncio.Lock()
        self._character_directory = None
        self._closing = False
        self._pending = {}
        self._text = TextMentions(self)
        self._sessions = SessionManager(
            self._is_allowed,
            _connect,
            can_process=self._can_process,
        )
        self._http = None
        self._budget = None

    def _initialize_files(self):
        self._character_directory = CharacterDirectory(self.directory)
        initialize(self.directory)

    async def cog_load(self):
        self.directory = cog_data_path(self)
        try:
            await _finish_before_cancellation(asyncio.to_thread(self._initialize_files))
            self._allowed.update(await self.config.allowed_guilds())
            async with self.config.budget_identity.get_lock():
                await _finish_before_cancellation(self._start_budget())
            self._http = aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(limit=8),
                cookie_jar=aiohttp.DummyCookieJar(),
                auto_decompress=False,
                trace_configs=[request_trace_config()],
            )
        except BaseException:
            if self._character_directory is not None:
                self._character_directory.close()
            if self._budget is not None:
                await _finish_before_cancellation(asyncio.to_thread(self._budget.close))
            raise

    async def _start_budget(self):
        group = await asyncio.to_thread(read_budget_group, self.directory)
        identity = await self.config.budget_identity()
        if identity == {}:
            # 처음 이관하는 Red를 이름과 무관하게 구별한다. 원장을 쓰기 전에 백업 대상에 저장한다.
            identity = {"id": uuid4().hex}
            await self.config.budget_identity.set(identity)
        elif not isinstance(identity, dict) or not (
            set(identity) in ({"id"}, {"id", "ledger"}, {"id", "ledger", "pending"})
            and all(
                isinstance(value, str) and re.fullmatch("[a-f0-9]{32}", value)
                for key, value in identity.items()
                if key != "pending"
            )
            and ("pending" not in identity or identity["pending"] is True)
        ):
            raise BudgetError("예산 원장 식별 정보를 확인하세요. 인스턴스와 원장의 같은 백업을 복원하세요.")
        self._budget = await asyncio.to_thread(
            BudgetLedger,
            budget_directory(data_manager.metadata_file().parent),
            group,
            expected_generation=identity.get("ledger"),
        )
        instance = data_manager.instance_name()
        legacy = await self.config.budget()
        if "ledger" not in identity:
            identity.update(ledger=self._budget.generation, pending=True)
            await self.config.budget_identity.set(identity)
        if identity.get("pending"):
            # 예산 이관 후 설정 쓰기가 실패하면 같은 ID로 멱등하게 재시도한다.
            await asyncio.to_thread(
                self._budget.prepare_migration, instance, legacy, migration_id=identity["id"]
            )
            del identity["pending"]
            await self.config.budget_identity.set(identity)
        await asyncio.to_thread(self._budget.start, instance, legacy, migration_id=identity["id"])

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
            # 새 쓰기는 _closing으로 차단하고, 이미 시작한 파일 교체가 끝날 때까지 기다린다.
            async with self._character_write_lock:
                if self._character_directory is not None:
                    self._character_directory.close()
            try:
                if self._http:
                    await self._http.close()
            finally:
                if self._budget is not None:
                    await asyncio.to_thread(self._budget.close)

    async def red_delete_data_for_user(self, *, user_id, **kwargs):
        """참여자의 말이나 그 내용을 인용한 답변이 남을 수 있는 텍스트 문맥을 지운다."""
        tasks = self._text.forget(user_id=user_id)
        if tasks:
            await _finish_before_cancellation(asyncio.gather(*tasks, return_exceptions=True))

    async def _can_process(self, channel):
        guild = channel.guild
        if await self.bot.cog_disabled_in_guild(self, guild):
            return False
        me = guild.me
        return bool(me and me.voice and me.voice.channel == channel)

    async def _services(self, settings):
        return await asyncio.to_thread(build_clients, settings, self._http, budget=self._budget)

    async def _require_owner(self, ctx):
        if not await self.bot.is_owner(ctx.author):
            raise commands.CheckFailure("봇 오너 전용 명령입니다.")

    def _check_open(self):
        if self._closing:
            raise commands.CheckFailure("음성 대화 기능을 다시 불러오는 중입니다.")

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
        """캐릭터 설정, 대화 허용 서버, 요청 한도와 음성 연결을 관리합니다."""

    @voicechat.group(invoke_without_command=True, ignore_extra=False)
    @commands.is_owner()
    async def character(self, ctx):
        """현재 캐릭터 Markdown을 오너 DM으로 받습니다."""
        await self._send_character(ctx)

    @character.command(name="download", ignore_extra=False)
    @commands.is_owner()
    async def character_download(self, ctx):
        """현재 캐릭터 Markdown을 오너 DM으로 받습니다."""
        await self._send_character(ctx)

    async def _send_character(self, ctx):
        await self._require_owner(ctx)
        from .configure import read_character

        try:
            data, revision = await asyncio.to_thread(read_character, self._character_directory)
        except SettingsError as exc:
            return await ctx.send(str(exc))
        except OSError:
            return await ctx.send("character.md를 읽을 수 없습니다. 파일 상태와 접근 권한을 확인하세요.")
        prefixes = await self.bot.get_valid_prefixes()
        if prefixes:
            instruction = (
                "파일을 편집한 뒤 이름을 유지하고 이 DM에서 다음 명령에 첨부하세요.\n"
                f"`{prefixes[-1]}voicechat character upload`"
            )
        else:
            instruction = "이 DM에서 파일을 다시 올리려면 먼저 Red의 전역 명령 접두사를 설정하세요."
        await self._require_owner(ctx)
        self._check_open()
        try:
            await ctx.author.send(
                instruction,
                file=discord.File(io.BytesIO(data), filename=f"character-{revision}.md"),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except (discord.HTTPException, aiohttp.ClientError, OSError):
            return await ctx.send("파일을 DM으로 보낼 수 없습니다. 봇의 DM을 허용한 뒤 다시 시도하세요.")
        if ctx.guild is not None:
            await ctx.send("현재 캐릭터 파일을 오너 DM으로 보냈습니다.")

    @character.command(name="upload", ignore_extra=False)
    @commands.is_owner()
    async def character_upload(self, ctx):
        """이 인스턴스의 캐릭터를 첨부한 Markdown 파일 하나로 바꿉니다."""
        await self._require_owner(ctx)
        from .configure import RevisionChanged, apply_character, character_revision

        attachments = ctx.message.attachments
        if len(attachments) != 1 or not attachments[0].filename.lower().endswith(".md"):
            return await ctx.send("이 명령에 .md 파일 하나를 첨부하세요.")
        attachment = attachments[0]
        if not 0 < attachment.size <= MAX_FILE_BYTES:
            return await ctx.send("비어 있지 않은 16 KiB 이하의 .md 파일을 첨부하세요.")
        # 브라우저가 중복 다운로드 이름에 번호를 붙여도 원래 버전을 확인한다.
        tagged = re.match(r"(?:SPOILER_)?character-([0-9a-f]{64})", attachment.filename, re.I)
        try:
            revision = await asyncio.to_thread(character_revision, self._character_directory)
            if tagged and tagged[1].lower() != revision:
                raise RevisionChanged
            self._check_open()
            try:
                data = await _read_attachment(self._http, attachment)
            except (aiohttp.ClientError, TimeoutError):
                return await ctx.send("첨부 파일을 받지 못했습니다. 잠시 후 다시 시도하세요.")
            async with self._character_write_lock:
                await self._require_owner(ctx)
                self._check_open()
                await _finish_before_cancellation(
                    asyncio.to_thread(apply_character, self._character_directory, data, revision)
                )
        except RevisionChanged:
            return await ctx.send("다른 변경이 먼저 적용되었습니다. 현재 파일을 다시 내려받아 편집하세요.")
        except SettingsError as exc:
            return await ctx.send(str(exc))
        except OSError:
            return await ctx.send("character.md를 갱신할 수 없습니다. 파일 상태와 접근 권한을 확인하세요.")
        await ctx.send("캐릭터 파일을 갱신했습니다. 다음 텍스트 멘션과 다음 음성 수신 시작부터 적용됩니다.")

    @voicechat.command()
    @commands.is_owner()
    async def allow(self, ctx, guild_id: int):
        """지정한 서버에서 텍스트 멘션과 음성 수신 시작을 허용합니다."""
        await self._require_owner(ctx)
        if not 0 < guild_id < 2**64:
            return await ctx.send("유효한 서버 ID를 입력하세요.")
        async with self._permissions_lock:
            self._check_open()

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

    def _spoken_names(self, guild, configured):
        return spoken_names(
            getattr(guild.me, "nick", None), getattr(self.bot.user, "name", None), configured
        )

    @voicechat.command()
    @commands.guild_only()
    async def names(self, ctx):
        """이 서버에서 인식하는 호출 이름과 다른 봇의 공개 이름과의 충돌을 봅니다."""
        guild = ctx.guild
        if not self._is_allowed(guild.id):
            return await ctx.send("봇 오너가 이 서버의 수신을 허용해야 합니다.")
        session = self._sessions.sessions.get(guild.id)
        if session is None:
            try:
                settings = await asyncio.to_thread(read_settings, self.directory)
            except SettingsError:
                return await ctx.send("음성 대화 설정을 확인하세요.")
            if not self._is_allowed(guild.id):
                return
            session = self._sessions.sessions.get(guild.id)
        names = session.current_names() if session else self._spoken_names(guild, settings.names)
        await ctx.send(
            name_report(names, guild.members, guild.me.id if guild.me else self.bot.user.id),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @voicechat.command()
    @commands.is_owner()
    async def limit(self, ctx, requests: Optional[int] = None):
        """이번 UTC 월의 GPT 요청 사용량을 보거나 그룹 전체의 요청 상한을 바꿉니다."""
        if requests is None:
            await self._show_budget(ctx, "usage", detailed=False)
        else:
            await self._show_budget(ctx, "limit", requests, detailed=False)

    @voicechat.command()
    @commands.is_owner()
    async def usage(self, ctx):
        """공유 그룹의 실행 현황, 월 사용량, 모델 단가와 예산을 봅니다."""
        await self._show_budget(ctx, "usage")

    @voicechat.command()
    @commands.is_owner()
    async def usd(self, ctx, amount: str):
        """월 달러 상한을 설정합니다. off를 지정하면 달러 상한을 끕니다."""
        await self._show_budget(ctx, "usd", amount)

    @voicechat.command()
    @commands.is_owner()
    async def price(self, ctx, model: str, input_rate: str, cached_rate: str, output_rate: str):
        """모델의 일반 입력·캐시 입력·출력 백만 토큰당 미국 달러 단가를 설정합니다."""
        await self._show_budget(ctx, "price", model, input_rate, cached_rate, output_rate)

    async def _show_budget(self, ctx, action, *values, detailed=True):
        await self._require_owner(ctx)
        try:
            report = await asyncio.to_thread(budget_report, self._budget, action, *values)
        except BudgetError as exc:
            return await ctx.send(str(exc))
        except (OSError, sqlite3.Error):
            return await ctx.send("공유 예산 저장소를 열거나 갱신할 수 없습니다. 파일 접근 권한과 상태를 확인하세요.")
        for page in pagify(format_budget(report, detailed=detailed)):
            await ctx.send(page, allowed_mentions=discord.AllowedMentions.none())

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
                partial(self._spoken_names, channel.guild, settings.names),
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
