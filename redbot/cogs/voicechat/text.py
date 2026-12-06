"""봇 계정이나 전용 역할을 멘션한 채널별로 짧은 캐릭터 대화만 기억한다."""

import asyncio
import copy
import hashlib
import logging
import os
import re
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone

import discord

from . import chat_tools, lookup
from .chat_reasoning import effective_effort
from .official import OfficialNews
from .services import MAX_TEXT_PAIRS, MAX_TRANSCRIPT_CHARS, ServiceError, Turn
from .session import MAX_TURNS
from .settings import SettingsError, build_engine, read_settings


log = logging.getLogger("red.cogs.voicechat")
MAX_TEXT_CHANNELS = 64
MAX_TEXT_MINUTES = 60
SECONDS_PER_MINUTE = 60
TEXT_REQUEST_SECONDS = 120
DISCORD_TIMEOUT = 30
_ADDRESS = re.compile(r"<@([!&]?)([0-9]+)>\s+")
_EXTRA_MENTION = re.compile(r"<@[!&]?[0-9]+>")


def valid_history_limits(minutes, pairs):
    return (
        type(minutes) is int
        and 1 <= minutes <= MAX_TEXT_MINUTES
        and type(pairs) is int
        and 0 <= pairs <= MAX_TEXT_PAIRS
    )


def _question(message, *, settings=False):
    me = message.guild.me
    if (
        me is None
        or message.author.bot
        or message.webhook_id is not None
        or message.type not in (discord.MessageType.default, discord.MessageType.reply)
        or not (
            isinstance(message.channel, (discord.TextChannel, discord.Thread))
            or settings
            and isinstance(message.channel, (discord.VoiceChannel, discord.StageChannel))
        )
    ):
        return None
    match = _ADDRESS.match(message.content)
    if match is None:
        return None
    role = None
    if match[1] == "&":
        # 이름이나 본문만으로 판단하지 않고 Discord가 실제 멘션으로 전달한 역할을 찾는다.
        role = next((r for r in message.role_mentions if str(r.id) == match[2]), None)
        if role is None or role.id == message.guild.id:
            return None
    elif match[2] != str(me.id) or not any(user.id == me.id for user in message.mentions):
        return None
    question = message.content[match.end() :].strip()
    limit = 2000 if settings else MAX_TRANSCRIPT_CHARS
    if 0 < len(question) <= limit and not _EXTRA_MENTION.search(question):
        return question, role
    return None


def _dedicated_role(bot, guild, role):
    me = guild.me
    if me is None or me.get_role(role.id) is not role:
        return False
    if role.managed:
        return role.tags is not None and role.tags.bot_id == me.id
    # 게이트웨이는 일반 역할에도 빈 tags 객체를 보낼 수 있다.
    tags = role.tags
    if tags is not None and (
        tags.is_bot_managed()
        or tags.is_integration()
        or tags.is_premium_subscriber()
        or tags.subscription_listing_id is not None
        or tags.is_available_for_purchase()
        or tags.is_guild_connection()
    ):
        log.debug("역할 멘션 무시: 일반 역할이 아님")
        return False
    # 멤버 일부만 보이면 공용 역할을 전용 역할로 오인할 수 있다.
    if not bot.intents.members or not guild.chunked:
        log.debug("역할 멘션 무시: 전체 멤버 확인 불가")
        return False
    if any(
        member.id != me.id and member.get_role(role.id) is not None for member in guild.members
    ):
        log.debug("역할 멘션 무시: 다른 멤버와 공유 중")
        return False
    return True


def _load_character(directory, http, budget):
    settings = read_settings(directory, text_only=True)
    return settings.character, build_engine(settings, http, budget=budget)


async def _is_thread_member(thread, user_id):
    try:
        async with asyncio.timeout(DISCORD_TIMEOUT):
            member = await thread.fetch_member(user_id)
    except (discord.Forbidden, discord.NotFound):
        return False
    return member.id == user_id


def _red_policy_inputs(bot, message):
    # 스레드의 무시 여부는 그 부모 채널과 부모의 카테고리 설정도 따른다.
    channel = message.channel
    perms = channel.permissions_for(message.author)
    return (
        channel.id,
        bot._ignored_cache.message_channel_scope(channel),
        message.author.id in bot.owner_ids,
        tuple(message.author._roles),
        message.guild.owner_id,
        perms.manage_guild,
        perms.manage_channels,
        perms.manage_threads,
    )


async def _delete_invalid_reply(posted):
    try:
        async with asyncio.timeout(DISCORD_TIMEOUT):
            await posted.delete()
    except discord.NotFound:
        pass
    except (discord.HTTPException, TimeoutError) as exc:
        log.warning("무효화된 캐릭터 답변의 Discord 삭제 실패 (%s)", type(exc).__name__)


@dataclass
class _Conversation:
    private_thread: discord.Thread | None
    minutes: int = 0
    history: deque = field(default_factory=lambda: deque(maxlen=0))
    speaker_key: bytes = field(default_factory=lambda: os.urandom(16))
    participants: set[str] = field(default_factory=set)
    requester: str | None = None
    task: asyncio.Task | None = None
    posting: bool = False
    expiry: asyncio.TimerHandle | None = None

    def speaker(self, user_id):
        return hashlib.blake2s(
            user_id.to_bytes(8, "big"), key=self.speaker_key, digest_size=5
        ).hexdigest()

    def involves(self, user_id):
        speaker = self.speaker(user_id)
        return speaker == self.requester or speaker in self.participants


class TextMentions:
    def __init__(self, cog):
        self.cog = cog
        self.news = OfficialNews()
        self.channels = {}
        self._active = {}

    def thread_members_removed(self, payload):
        room = self.channels.get((payload.guild_id, payload.thread_id))
        if room is None or room.private_thread is None or room.requester is None:
            return
        if any(
            room.speaker(int(user_id)) == room.requester
            for user_id in payload.data["removed_member_ids"]
        ):
            self.forget(payload.guild_id, channel_id=payload.thread_id)

    def forget(self, guild_id=None, *, channel_id=None, user_id=None):
        def matches(key, room):
            return (
                (guild_id is None or guild_id == key[0])
                and (channel_id is None or channel_id == key[1])
                and (user_id is None or room.involves(user_id))
            )

        for key, room in list(self.channels.items()):
            if matches(key, room):
                del self.channels[key]
                room.history.clear()
                if room.expiry:
                    room.expiry.cancel()
                if room.task and not room.posting and room.task is not asyncio.current_task():
                    room.task.cancel()
        # 이미 철회된 방도 늦게 도착한 Discord 전송 결과의 삭제가 끝날 때까지 추적한다.
        return [
            task
            for task, (key, room) in self._active.items()
            if task is not asyncio.current_task() and matches(key, room)
        ]

    def _expire(self, key, room):
        if room.expiry:
            room.expiry.cancel()
            room.expiry = None
        loop = asyncio.get_running_loop()
        while room.history and room.history[0][0] <= loop.time():
            room.history.popleft()
        if room.history:
            room.expiry = loop.call_at(room.history[0][0], self._expire, key, room)
        elif room.task is None:
            del self.channels[key]

    def _discord_permitted(self, message, uncached_author, history_used=False):
        channel, guild = message.channel, message.guild
        me = guild.me
        author = guild.get_member(message.author.id) or uncached_author
        if (
            guild.unavailable
            or me is None
            or author is None
            or (history_used and uncached_author is not None)
            or self.cog.bot.get_guild(guild.id) is not guild
            or guild.get_channel_or_thread(channel.id) is not channel
        ):
            return False
        thread = isinstance(channel, discord.Thread)
        if thread:
            if channel.parent is None or channel.archived or channel.locked:
                return False
        for member in (me, author):
            perms = channel.permissions_for(member)
            if not perms.view_channel or (history_used and not perms.read_message_history):
                return False
            if not (perms.send_messages_in_threads if thread else perms.send_messages):
                return False
        return True

    async def _permitted(self, message, uncached_author, history_used=False):
        bot = self.cog.bot
        revision = bot._message_policy_revision(message.guild)
        if revision is None or await bot.cog_disabled_in_guild(self.cog, message.guild):
            return False
        if not self._discord_permitted(message, uncached_author, history_used):
            return False
        author = message.guild.get_member(message.author.id) or uncached_author
        if author is not message.author:
            # 원본 이벤트는 보존하고 Red의 역할별 차단·무시 판정에는 현재 멤버를 전달한다.
            message = copy.copy(message)
            message.author = author
        policy_inputs = _red_policy_inputs(bot, message)
        return (
            await bot.message_eligible_as_command(message)
            and not await bot.cog_disabled_in_guild(self.cog, message.guild)
            and bot._message_policy_revision(message.guild) == revision
            and self._discord_permitted(message, uncached_author, history_used)
            and (message.guild.get_member(author.id) or uncached_author) is author
            and _red_policy_inputs(bot, message) == policy_inputs
        )

    async def handle(self, message):
        if message.guild is None or not self.cog._is_allowed(message.guild.id):
            return
        addressed = _question(message)
        if addressed is None or len(self._active) >= MAX_TEXT_CHANNELS:
            return
        question, role = addressed
        if role is not None and not _dedicated_role(self.cog.bot, message.guild, role):
            return
        # 멤버 캐시가 없는 구성은 이벤트의 작성자로 현재 질문만 허용한다.
        # 처음에 캐시된 멤버가 나중에 사라지면 퇴장 전의 권한으로 되돌아가지 않는다.
        uncached_author = None
        if message.guild.get_member(message.author.id) is None and isinstance(
            message.author, discord.Member
        ):
            uncached_author = message.author
        key = (message.guild.id, message.channel.id)
        channel = message.channel
        private_thread = (
            channel if isinstance(channel, discord.Thread) and channel.is_private() else None
        )
        room = self.channels.get(key)
        if room is not None and room.private_thread is not private_thread:
            if message.guild.get_channel_or_thread(channel.id) is not channel:
                return
            self.forget(key[0], channel_id=key[1])
            room = None
        if room is None:
            if len(self.channels) >= MAX_TEXT_CHANNELS:
                return
            room = self.channels[key] = _Conversation(private_thread)
        if room.task is not None:
            return
        room.task = asyncio.current_task()
        room.requester = room.speaker(message.author.id)
        self._active[room.task] = key, room
        loop = asyncio.get_running_loop()
        received = loop.time()
        deadline = received + TEXT_REQUEST_SECONDS

        async def permitted(history_used=False):
            return (
                await self._permitted(message, uncached_author, history_used)
                and self.cog._is_allowed(key[0])
                and self.channels.get(key) is room
                and (role is None or _dedicated_role(self.cog.bot, message.guild, role))
                and loop.time() < deadline
            )

        async def requester_permitted(history_used=False):
            if not await permitted(history_used):
                return False
            if private_thread is None or self.cog.bot.intents.members:
                return True
            # 멤버 인텐트가 없으면 타인의 스레드 퇴장 이벤트가 오지 않는다.
            if not await _is_thread_member(private_thread, message.author.id):
                if self.channels.get(key) is room:
                    self.forget(key[0], channel_id=key[1])
                return False
            return await permitted(history_used)

        try:
            if not room.minutes:
                # 한도를 바꾸면 기존 방을 비운다. 저장 중 생긴 방은 새 설정을 기다린다.
                setting = self.cog.config.guild_from_id(key[0]).text_history
                async with setting.get_lock():
                    limits = await setting()
                if not valid_history_limits(limits["minutes"], limits["pairs"]):
                    raise SettingsError("텍스트 대화 기록 한도를 확인하세요.")
                room.minutes = limits["minutes"]
                room.history = deque(maxlen=limits["pairs"])
            if not await permitted():
                return
            self._expire(key, room)
            if private_thread is not None and not room.history:
                if not await permitted():
                    return
                # SDK 캐시는 퇴장 뒤에도 me와 members를 보존하므로 새 문맥에서 봇의 가입을 확인한다.
                bot_id = self.cog.bot.user.id
                if not await _is_thread_member(private_thread, bot_id) or not await permitted():
                    return
            character, engine = await asyncio.to_thread(
                _load_character, self.cog.directory, self.cog._http, self.cog._budget
            )
            if not await permitted():
                return
            self._expire(key, room)
            # 답변이 예전 발언을 인용할 수 있어 문맥이 이어진 동안에는 참여 표식도 보존한다.
            if room.requester not in room.participants and len(room.participants) >= MAX_TURNS:
                room.history.clear()
                room.participants.clear()
            current = Turn(room.requester, message.created_at.isoformat(), question)
            history_used = bool(room.history) and self._discord_permitted(
                message, uncached_author, history_used=True
            )
            prior = (
                next(
                    (
                        ref
                        for _, pair, ref in reversed(room.history)
                        if pair[0].speaker == current.speaker
                    ),
                    None,
                )
                if history_used
                else None
            )
            request = lookup.route(question, prior)
            if request and not request.previous_url:
                history_used = False
            earliest_expiry = room.history[0][0] if history_used else deadline

            async def can_send():
                # 원장 잠금을 기다리는 동안 바뀐 권한과 전송할 문맥의 만료를 확인한다.
                return await requester_permitted(history_used) and loop.time() < earliest_expiry

            if request:
                result = await chat_tools.run_lookup(
                    self.cog, key[0], request, engine, character, can_send
                )
            else:
                turns = (
                    [turn for _, pair, _ in room.history for turn in pair] if history_used else []
                )
                override = await self.cog.config.chat_effort_override()
                result = await chat_tools.respond(
                    self.cog,
                    key[0],
                    [*turns, current],
                    prior,
                    engine,
                    character,
                    can_send,
                    effort=effective_effort(engine.model, override),
                )
            if not await requester_permitted(history_used):
                return
            # POST가 이미 수락됐을 수 있으므로 철회돼도 메시지 ID를 받을 기회를 남긴다.
            room.posting = True
            async with asyncio.timeout(DISCORD_TIMEOUT):
                posted = await message.channel.send(
                    result.text, allowed_mentions=discord.AllowedMentions.none(), silent=True
                )
            keep = False
            try:
                if self.channels.get(key) is room:
                    async with asyncio.timeout(DISCORD_TIMEOUT):
                        keep = await requester_permitted(history_used)
            finally:
                if not keep:
                    await _delete_invalid_reply(posted)
            if keep:
                if role is not None:
                    log.info("전용 역할 멘션 답변 전송 완료")
                answer = Turn("캐릭터", datetime.now(timezone.utc).isoformat(), result.memory)
                expires = received + room.minutes * SECONDS_PER_MINUTE
                if room.history.maxlen and loop.time() < expires:
                    room.history.append((expires, (current, answer), result.reference))
                    room.participants.add(room.requester)
        except asyncio.CancelledError:
            if self.channels.get(key) is room:
                raise
        except (SettingsError, ServiceError, discord.HTTPException, TimeoutError) as exc:
            log.warning("캐릭터 멘션 응답 실패 (%s)", type(exc).__name__)
        finally:
            self._active.pop(room.task)
            room.task = None
            room.requester = None
            room.posting = False
            if self.channels.get(key) is room:
                self._expire(key, room)
