import asyncio
import io
import logging
import re
import secrets
import sqlite3
from functools import partial
from types import SimpleNamespace
from typing import Optional
from uuid import uuid4

import aiohttp
import discord
from yarl import URL

from redbot.core import Config, commands, data_manager
from redbot.core.data_manager import cog_data_path
from redbot.core.utils.chat_formatting import pagify

from .account_consent import AccountConsent
from .budget import BudgetError, BudgetLedger, budget_directory
from .budget_admin import budget_report, format_budget
from .character_directory import CharacterDirectory
from .consent_menu import NoticeView, open_menus
from .lookup import DEFAULT_LOOKUP, configure_lookup
from .names import name_report, spoken_names
from .output_limits import output_limit
from .owner_assistant import OwnerAssistant
from .reply_lengths import reply_limit
from .services import MAX_TEXT_PAIRS, ServiceError, request_trace_config
from .session import MAX_SESSIONS, SessionError, SessionManager
from .settings import (
    MAX_FILE_BYTES,
    SettingsError,
    build_clients,
    initialize,
    read_budget_group,
    read_settings,
)
from .text import MAX_TEXT_MINUTES, TextMentions, valid_history_limits


log = logging.getLogger("red.cogs.voicechat")

NOTICE = (
    "음성 참여는 기본적으로 꺼져 있습니다. 이번 대화에 참여하거나 이 봇에 항상 참여하기로 동의한 사람의 발화만 STT 서버로 보냅니다. "
    "자동 참여는 DM 알림을 보낸 뒤 시작합니다. DM을 받을 수 없으면 아래 ‘내 음성 참여 설정’에서 직접 참여하세요. "
    "최근 2분 안의 전사와 재생을 마친 봇 답변을 합해 최대 20개를 임시 화자 표시·시각과 함께 메모리에 보관합니다. "
    "참여자가 봇 이름을 언급하거나 답을 받은 사람이 후속 시간 안에 말하면 "
    "이 대화와 호출 이름·캐릭터 설정을 OpenAI에 보낼 수 있습니다. "
    "비슷한 발음을 허용한 호출 이름도 전송 대상입니다. voicechat names로 확인하세요. "
    "답변과 감정은 TTS 서버에 보내며, CLOVA 백엔드 사용 시 NAVER Cloud CLOVA Dubbing에도 전송됩니다. "
    "답변은 채널 전체에 들립니다. 공용 STT 원문 기록은 별도 동의가 필요합니다. 버튼 또는 DM의 voicechat consent 명령에서 언제든 철회할 수 있습니다. 관리자는 voicechat stop으로 종료할 수 있습니다."
)


async def _finish_before_cancellation(operation):
    # 취소가 반복돼도 이미 시작한 저장·정리가 끝난 뒤 호출자에게 취소를 전달한다.
    task = asyncio.ensure_future(operation)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            try:
                await asyncio.wait({task})
            except asyncio.CancelledError:
                continue
        if not task.cancelled() and (error := task.exception()) is not None:
            log.error("호출자가 취소된 뒤 작업을 마치지 못했습니다 (%s)", type(error).__name__)
        raise


async def _connect(channel, on_utterance, *, consent_for, on_leave, can_play):
    # 별도로 배포하는 음성 전송 모듈은 수신을 시작할 때 불러온다.
    from .transport import connect_voice

    return await connect_voice(
        channel, on_utterance, consent_for=consent_for, on_leave=on_leave, can_play=can_play
    )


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
        self._observers = getattr(bot, "_voice_policy_observers", None)
        self.config = Config.get_conf(self, identifier=5986147602, force_registration=True)
        self.config.register_global(
            allowed_guilds=[],
            budget={"month": "", "used": 0, "limit": 300},
            budget_identity={},
            chat_effort_override=None,
            output_chat=None,
            output_lookup=None,
            output_settings=None,
            output_voice=None,
            reply_chat=None,
            reply_voice=None,
            reply_lookup=None,
        )
        self.config.register_guild(audience="owner", text_history={"minutes": 2, "pairs": 9})
        self.config.register_guild(lookup=DEFAULT_LOOKUP.copy(), lookup_usage=["", 0])
        self.config.register_user(voice_opt_ins={}, owner_dm_ai=0)
        self._accounts = AccountConsent(self, _finish_before_cancellation)
        self._audio_config = None
        self._allowed = set()
        self._permissions_lock = asyncio.Lock()
        self._character_write_lock = asyncio.Lock()
        self._character_directory = None
        self._closing = False
        self._pending = {}
        self._text = TextMentions(self)
        self._assistant = OwnerAssistant(self)
        self._sessions = SessionManager(
            self._is_allowed,
            _connect,
            can_process=self._can_process,
            present=self._present,
            can_participate=self._can_participate,
            empty_disconnect_delay=self._empty_disconnect_delay,
        )
        self._http = None
        self._budget = None

    def _initialize_files(self):
        from .configure import RevisionChanged, migrate_default_character

        self._character_directory = CharacterDirectory(self.directory)
        initialize(self.directory)
        try:
            migrate_default_character(self._character_directory)
        except (RevisionChanged, OSError, ValueError, RuntimeError):
            # 파일을 안전하게 확인할 수 없어도 오너가 새 성격을 업로드할 수 있어야 한다.
            log.warning("기존 캐릭터 기본 문구를 확인하거나 갱신할 수 없어 자동 변경을 건너뛰었습니다.")

    async def cog_load(self):
        self.directory = cog_data_path(self)
        try:
            await _finish_before_cancellation(asyncio.to_thread(self._initialize_files))
            self._allowed.update(await self.config.allowed_guilds())
            await self._accounts.load()
            async with self.config.budget_identity.get_lock():
                await _finish_before_cancellation(self._start_budget())
            self._http = aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(limit=8),
                cookie_jar=aiohttp.DummyCookieJar(),
                auto_decompress=False,
                trace_configs=[request_trace_config()],
            )
            if self._observers is not None:
                self._observers.add(self._observe_policy)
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
        self._assistant.forget()
        if self._observers is not None:
            self._observers.discard(self._observe_policy)
        text_tasks = self._text.forget()
        for cancelled in self._pending.values():
            cancelled.set()
        await _finish_before_cancellation(self._close_resources(text_tasks))

    async def _close_resources(self, text_tasks):
        try:
            await self._assistant.drain()
            await asyncio.gather(*text_tasks, return_exceptions=True)
            await self._sessions.close()
        finally:
            await self._accounts.close()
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
        """요청자의 음성 동의, 텍스트 문맥과 설정 메뉴를 지운다."""
        self._assistant.forget(user_id)
        tasks = self._text.forget(user_id=user_id)
        try:
            await _finish_before_cancellation(self._accounts.delete(user_id))
        finally:
            if tasks:
                await _finish_before_cancellation(asyncio.gather(*tasks, return_exceptions=True))

    async def _empty_disconnect_delay(self, guild):
        # 음악 기능을 불러오지 않은 서버에서도 audioset emptydisconnect 설정을 공유한다.
        if self._audio_config is None:
            self._audio_config = Config.get_conf(
                None, 2711759130, cog_name="Audio", force_registration=True
            )
        settings = await self._audio_config.guild(guild).all()
        seconds = settings.get("emptydc_timer")
        if settings.get("emptydc_enabled") is True and type(seconds) is int and seconds > 0:
            return seconds
        return 0

    async def _can_process(self, channel):
        guild = channel.guild
        if await self.bot.cog_disabled_in_guild(self, guild):
            return False
        me = guild.me
        if not me or not me.voice or me.voice.channel != channel or guild.unavailable:
            return False
        permissions = channel.permissions_for(me)
        return permissions.view_channel and permissions.connect and permissions.speak

    def _present(self, channel, user_id, audience):
        guild = channel.guild
        me = guild.me
        member = guild.get_member(user_id)
        if not (
            not guild.unavailable
            and me
            and me.voice
            and me.voice.channel == channel
            and not any(getattr(me.voice, flag, False) for flag in ("mute", "suppress", "deaf"))
            and self.bot.user
            and me.id == self.bot.user.id
            and member
            and member.id == user_id
            and not member.bot
            and member.id != me.id
            and member.voice
            and member.voice.channel == channel
            and not member.voice.mute
            and not member.voice.suppress
            and (
                audience == "participants"
                or (audience == "owner" and user_id in self.bot.owner_ids)
            )
        ):
            return None
        # 소켓과 재생 스레드는 Discord 이벤트의 처리나 비동기 확인을 기다릴 수 없다.
        revision = self.bot._disabled_cog_cache.enabled_revision(self.qualified_name, guild.id)
        if revision is None or member.is_timed_out():
            return None
        for participant in (me, member):
            permissions = channel.permissions_for(participant)
            if not (permissions.view_channel and permissions.connect and permissions.speak):
                return None
        # 두 번의 정책 변경이나 퇴장 직후 재입장도 이전 동의를 되살리지 않는다.
        return (
            me.id,
            me.voice,
            member.voice,
            tuple(member._roles),
            revision,
            self.bot._ignored_cache.revision,
            self.bot._whiteblacklist_cache.revision,
        )

    async def _can_participate(self, channel, user_id, audience):
        revision = self.bot._message_policy_revision(channel.guild)
        if revision is None or not await self._can_process(channel):
            return False
        member = channel.guild.get_member(user_id)
        if member is None or not await self.bot.allowed_by_whitelist_blacklist(member):
            return False
        context = SimpleNamespace(
            author=member,
            guild=channel.guild,
            channel=channel,
            permissions=channel.permissions_for(member),
        )
        if not await self.bot.ignored_channel_or_guild(context):
            return False
        permissions = channel.permissions_for(member)
        return (
            permissions.view_channel
            and permissions.connect
            and permissions.speak
            and not member.is_timed_out()
            and self.bot._message_policy_revision(channel.guild) == revision
        )

    async def _output_limit(self, key):
        return await output_limit(self, key)

    async def _reply_limit(self, key):
        return await reply_limit(self, key)

    async def _services(self, settings):
        return await asyncio.to_thread(
            build_clients,
            settings,
            self._http,
            budget=self._budget,
            output_limit=self._output_limit,
            reply_limit=self._reply_limit,
        )

    async def _require_owner(self, ctx):
        if not await self.bot.is_owner(ctx.author):
            raise commands.CheckFailure("봇 오너 전용 명령입니다.")

    def _check_open(self):
        if self._closing:
            raise commands.CheckFailure("음성 대화 기능을 다시 불러오는 중입니다.")

    async def _check_server_change(self, ctx, guild_id, command, current, expected):
        # 자연어 요청은 기존 명령과 같은 잠금 안에서 대상, 권한과 이전 값을 확인한다.
        if expected is not None:
            guild = self.bot.get_guild(guild_id)
            if (
                guild is None
                or await self.bot.cog_disabled_in_guild(self, guild)
                or self.bot.get_guild(guild_id) is not guild
                or guild.unavailable
                or not self.voicechat.is_enabled(guild)
                or not command.is_enabled(guild)
            ):
                raise SettingsError("이 서버에서 설정을 변경할 수 없어요.")
            if current != expected:
                raise SettingsError("확인하는 동안 설정이 바뀌었어요. 현재 값을 보고 다시 요청해 주세요.")
        await self._require_owner(ctx)
        self._check_open()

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
        """캐릭터, 대화 허용 서버, 요청 한도와 음성 연결을 관리합니다.

        봇 소유자는 DM에 '설정 도움말'을 보내거나 서버에서 봇을 멘션해 설정을 관리할 수 있습니다.
        """

    @voicechat.command()
    async def consent(self, ctx):
        """DM에서 내 음성 참여와 공용 전사 기록 동의를 관리합니다."""
        await open_menus(self, ctx)

    @voicechat.command(ignore_extra=False)
    @commands.guild_only()
    @commands.is_owner()
    async def history(self, ctx, minutes: int = None, pairs: int = None):
        """이 서버에서 텍스트 멘션에 참고할 대화 기록의 한도를 조회하거나 바꿉니다.

        분과 쌍 수를 차례로 입력하세요. 0쌍이면 기록을 끕니다.
        한도를 바꾸면 이 서버의 임시 텍스트 기록을 비우고 진행 중인 답변을 중단합니다.
        """
        await self._require_owner(ctx)
        await ctx.send(await self._set_history(ctx, ctx.guild.id, minutes, pairs))

    async def _set_history(self, ctx, guild_id, minutes, pairs, *, expected=None):
        update = minutes is not None or pairs is not None
        if update and not valid_history_limits(minutes, pairs):
            return (
                f"시간(1~{MAX_TEXT_MINUTES}분)과 대화 수(0~{MAX_TEXT_PAIRS}쌍)를 함께 입력하세요. "
                "0쌍이면 텍스트 기록을 끕니다."
            )
        setting = self.config.guild_from_id(guild_id).text_history
        async with setting.get_lock():
            current = await setting()
            await self._check_server_change(ctx, guild_id, self.history, current, expected)
            changed = update and (minutes, pairs) != (current["minutes"], current["pairs"])
            if changed:
                self._text.forget(guild_id)
                await _finish_before_cancellation(
                    setting.set({"minutes": minutes, "pairs": pairs})
                )
            else:
                minutes, pairs = current["minutes"], current["pairs"]
        if pairs:
            status = (
                f"이 서버에서는 같은 채널이나 스레드의 최근 {minutes}분, 최대 {pairs}쌍을 참고합니다. "
                "질문자와 봇 모두 메시지 기록 읽기 권한이 있어야 합니다."
            )
        else:
            status = f"이 서버의 텍스트 기록은 꺼져 있습니다({minutes}분, 0쌍). 현재 멘션에만 답합니다."
        if changed:
            status += " 이 서버의 기존 임시 텍스트 기록을 비웠습니다."
        return status

    @voicechat.command(ignore_extra=False)
    @commands.guild_only()
    @commands.is_owner()
    async def lookup(self, ctx, name: str = None, value: str = None):
        """이 서버의 게임 공지, 웹 검색, 요약 모델과 추론 수준을 설정합니다.

        official 또는 web 뒤에 on/off를 입력하세요. provider는 openai/searxng입니다.
        model, effort(low/medium/high/xhigh), daily(0~100회)도 각각 설정할 수 있습니다.
        설정 변경 시 이 서버의 임시 텍스트 기록을 비우고 진행 중인 답변을 중단합니다.
        """
        await configure_lookup(self, ctx, name, value)

    @voicechat.command(ignore_extra=False)
    @commands.is_owner()
    async def audience(self, ctx, guild_id: int, mode: str = None):
        """서버의 참여 범위를 조회하거나 owner 또는 participants로 바꿉니다."""
        await self._require_owner(ctx)
        await ctx.send(await self._set_audience(ctx, guild_id, mode))

    async def _set_audience(self, ctx, guild_id, mode, *, expected=None):
        if not 0 < guild_id < 2**64 or mode not in (None, "owner", "participants"):
            return "서버 ID와 owner(오너만) 또는 participants(채널 참여자)를 입력하세요."
        setting = self.config.guild_from_id(guild_id).audience
        async with setting.get_lock():
            current = await setting()
            await self._check_server_change(ctx, guild_id, self.audience, current, expected)
            if mode is not None and mode != current:
                self._cancel_start(guild_id)
                try:
                    await _finish_before_cancellation(self._sessions.stop(guild_id))
                except SessionError:
                    return "수신을 차단했습니다. 연결을 해제한 뒤 설정을 다시 변경하세요."
                await self._check_server_change(ctx, guild_id, self.audience, current, expected)
                await _finish_before_cancellation(setting.set(mode))
                current = mode
        scope = "채널 참여자" if current == "participants" else "봇 오너만"
        return f"서버 {guild_id}의 참여 범위는 {scope}입니다. 범위를 바꾸면 연결이 종료됩니다. 다음 연결에서도 각자 직접 동의해야 합니다."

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

    @voicechat.command(ignore_extra=False)
    @commands.is_owner()
    async def allow(self, ctx, guild_id: int = None):
        """서버 전체에서 텍스트 멘션과 음성 수신 시작을 허용합니다.

        서버 ID를 생략하면 현재 서버를 허용합니다. DM에서는 서버 ID가 필요합니다.
        """
        await self._require_owner(ctx)
        if guild_id is None:
            if ctx.guild is None:
                return await ctx.send(
                    f"DM에서는 서버 ID가 필요합니다. `{ctx.clean_prefix}voicechat allow <서버 ID>`로 입력하세요."
                )
            guild_id = ctx.guild.id
        await ctx.send(await self._set_allowed(ctx, guild_id, True))

    @voicechat.command()
    @commands.is_owner()
    async def revoke(self, ctx, guild_id: int):
        """지정한 서버의 허용을 회수하고 텍스트 및 음성 대화를 종료합니다."""
        await self._require_owner(ctx)
        await ctx.send(await self._set_allowed(ctx, guild_id, False))

    async def _set_allowed(self, ctx, guild_id, allowed: bool, *, expected=None):
        if not 0 < guild_id < 2**64:
            return "유효한 서버 ID를 입력하세요."
        if not isinstance(allowed, bool):
            raise SettingsError("허용 여부를 선택하세요.")
        stopping = None
        saved = disconnected = False
        try:
            async with self._permissions_lock:
                command = self.allow if allowed else self.revoke
                await self._check_server_change(
                    ctx, guild_id, command, guild_id in self._allowed, expected
                )
                if allowed:

                    async def save_allowance():
                        await self.config.allowed_guilds.set(sorted(self._allowed | {guild_id}))
                        self._allowed.add(guild_id)

                    await _finish_before_cancellation(save_allowance())
                    return f"서버 {guild_id}에서 텍스트 멘션과 음성 대화를 허용했습니다."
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
        return message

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
            name_report(
                names,
                guild.members,
                guild.me.id if guild.me else self.bot.user.id,
                phonetic_names=session.phonetic_names if session else settings.phonetic_names,
            ),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @voicechat.command(ignore_extra=False)
    @commands.is_owner()
    async def limit(self, ctx, requests: Optional[str] = None):
        """이번 UTC 월의 GPT 요청 사용량을 보거나 그룹 전체의 요청 상한을 바꿉니다.

        0~20000회 또는 off(무제한)를 지정하세요. 0은 새 요청을 차단합니다.
        횟수 제한을 해제해도 사용량 집계와 달러 상한은 유지됩니다.
        """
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
        intents = self.bot.intents
        if not (intents.guilds and intents.members and intents.voice_states):
            return await ctx.send(
                "퇴장과 권한 회수를 확인하려면 Guilds, Server Members, Voice States 인텐트가 필요합니다."
            )
        if self._observers is None or self._observe_policy not in self._observers:
            return await ctx.send("채널 이동 시 동의를 만료하려면 Red 본체도 갱신하고 다시 시작하세요.")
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
        notice = None
        try:
            setting = self.config.guild_from_id(guild_id).audience
            async with setting.get_lock():
                audience = await setting()
                if audience not in ("owner", "participants"):
                    return await ctx.send("오너가 voicechat audience로 참여 범위를 다시 설정해야 합니다.")
            settings = await asyncio.to_thread(read_settings, self.directory)
            services = await self._services(settings)
            if cancelled.is_set():
                return
            await services.stt.stt_health()
            if cancelled.is_set():
                return
            await services.tts.health()
            if cancelled.is_set() or getattr(ctx.author.voice, "channel", None) != channel:
                return
            session_id = secrets.token_hex(16)
            notice = NoticeView(self, channel, session_id)
            await channel.send(
                NOTICE, view=notice, allowed_mentions=discord.AllowedMentions.none()
            )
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
                timing=settings.timing,
                phonetic_names=settings.phonetic_names,
                previous_voice_state=previous_voice_state,
                session_id=session_id,
                audience=audience,
                notice=notice,
            )
            notice = None
            session = self._sessions.sessions[guild_id]
            session.accounts = self._accounts
            session.handle.on_reconnect = session.voice_reconnect
            for member in channel.members:
                self._accounts.schedule(session, member.id)
        except SettingsError as exc:
            return await ctx.send(str(exc))
        except (ServiceError, ValueError):
            return await ctx.send(
                "STT·TTS 주소, 인증 토큰, 모델 설정과 워커 상태를 확인하세요. STT는 요청별 기록 동의를 지원하는 버전이 필요합니다."
            )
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
            if notice is not None:
                notice.stop()
            self._pending.pop(guild_id, None)
        await ctx.send(f"{channel.mention}에 연결했습니다. 음성 채널 공지에서 내 참여 상태를 확인해 주세요.")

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
        if not await self._assistant.handle(ctx):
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

    def _observe_policy(self, event, *args):
        if event == "disconnect":
            for guild_id in self._occupied_guilds():
                self._interrupt(guild_id)
            return
        item = args[0]
        if event in {"guild_unavailable", "guild_remove"}:
            self._interrupt(item.id)
            return
        if event == "guild_update":
            if item.owner_id != args[1].owner_id:
                self._interrupt(item.id)
            return
        guild_id = item.guild.id
        session = self._sessions.sessions.get(guild_id)
        if session is None:
            return
        try:
            if event == "voice_state_update":
                member, before, after = args
                if member == member.guild.me:
                    if after.channel is None and after is session.previous_voice_state:
                        return
                    if before.channel == session.channel and (
                        before.channel != after.channel
                        or after.mute
                        or after.suppress
                        or after.deaf
                    ):
                        self._interrupt(guild_id)
                else:
                    moved = before.channel != after.channel
                    if member.id in session.versions and (moved or after.mute or after.suppress):
                        session.invalidate(member.id)
                    if moved:
                        if not member.bot:
                            session.track_presence(before.channel, after.channel)
                        session.reconnecting.discard(member.id)
                        if after.channel == session.channel:
                            self._accounts.schedule(session, member.id)
            elif event in {"member_update", "member_remove"}:
                if event == "member_update":
                    before, after = args
                    if (
                        before.roles == after.roles
                        and before.timed_out_until == after.timed_out_until
                    ):
                        return
                if item.id == self.bot.user.id:
                    self._interrupt(guild_id)
                elif item.id in session.versions:
                    session.invalidate(item.id)
            elif event in {"guild_channel_update", "guild_channel_delete"}:
                if item.id not in (session.channel.id, session.channel.category_id):
                    return
                if event == "guild_channel_update":
                    before, after = args
                    if (
                        before.overwrites == after.overwrites
                        and before.category_id == after.category_id
                    ):
                        return
                self._interrupt(guild_id)
            elif event == "guild_role_delete" or (
                event == "guild_role_update" and item.permissions != args[1].permissions
            ):
                self._interrupt(guild_id)
        except Exception:
            self._interrupt(guild_id)
            raise

    def _interrupt(self, guild_id):
        self._cancel_start(guild_id)
        if session := self._sessions.sessions.get(guild_id):
            # 동의와 메모리는 지금 폐기하고 느린 연결 해제만 별도 작업에서 기다린다.
            self._sessions._begin_stop(guild_id, session)

    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        if member != member.guild.me:
            return
        if before.channel == after.channel:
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
        self._assistant.forget()
        self._text.forget()
        await asyncio.gather(*(self._stop(guild_id) for guild_id in self._occupied_guilds()))
