"""직접 멘션을 보낸 채널별로 캐릭터와 주고받은 짧은 대화만 기억한다."""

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

from .services import MAX_TRANSCRIPT_CHARS, ServiceError, Turn
from .session import HISTORY_SECONDS, MAX_TURNS
from .settings import SettingsError, build_engine, read_settings


log = logging.getLogger("red.cogs.voicechat")
MAX_TEXT_CHANNELS = 64
DISCORD_TIMEOUT = 30
_ADDRESS = re.compile(r"<@!?([0-9]+)>\s+")
_EXTRA_MENTION = re.compile(r"<@[!&]?[0-9]+>")


def _question(message):
    me = message.guild.me
    if (
        me is None
        or message.author.bot
        or message.webhook_id is not None
        or message.type not in (discord.MessageType.default, discord.MessageType.reply)
        or not isinstance(message.channel, (discord.TextChannel, discord.Thread))
    ):
        return None
    match = _ADDRESS.match(message.content)
    if (
        match is None
        or match[1] != str(me.id)
        or not any(user.id == me.id for user in message.mentions)
    ):
        return None
    question = message.content[match.end() :].strip()
    if 0 < len(question) <= MAX_TRANSCRIPT_CHARS and not _EXTRA_MENTION.search(question):
        return question
    return None


def _load_character(directory, http):
    settings = read_settings(directory)
    return settings.character, build_engine(settings, http)


async def _is_thread_member(thread, user_id):
    try:
        async with asyncio.timeout(DISCORD_TIMEOUT):
            member = await thread.fetch_member(user_id)
    except (discord.Forbidden, discord.NotFound):
        return False
    return member.id == user_id


def _red_policy_inputs(message):
    # Red가 멤버의 역할로 차단 목록을, 채널 관리 권한으로 ignore 예외를 판단한다.
    perms = message.channel.permissions_for(message.author)
    return (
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
    # 다음 질문까지 포함해 엔진의 한도를 지키고 질문과 답을 항상 쌍으로 만료시킨다.
    history: deque = field(default_factory=lambda: deque(maxlen=(MAX_TURNS - 1) // 2))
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
        if await bot.cog_disabled_in_guild(self.cog, message.guild):
            return False
        if not self._discord_permitted(message, uncached_author, history_used):
            return False
        author = message.guild.get_member(message.author.id) or uncached_author
        if author is not message.author:
            # 원본 이벤트는 보존하고 Red의 역할별 차단·무시 판정에는 현재 멤버를 전달한다.
            message = copy.copy(message)
            message.author = author
        policy_inputs = _red_policy_inputs(message)
        return (
            await bot.message_eligible_as_command(message)
            and self._discord_permitted(message, uncached_author, history_used)
            and (message.guild.get_member(author.id) or uncached_author) is author
            and _red_policy_inputs(message) == policy_inputs
        )

    async def _is_command(self, message):
        bot = self.cog.bot
        ctx = await bot._get_command_context(message)
        if ctx.valid:
            return True
        # Alias와 CustomCommands는 등록 명령이 없어도 독립적으로 메시지를 처리한다.
        alias = bot.get_cog("Alias")
        if alias and not await bot.cog_disabled_in_guild(alias, message.guild):
            try:
                prefix = await alias.get_prefix(message)
            except ValueError:
                pass
            else:
                name = message.content[len(prefix) :].split(" ", 1)[0]
                if await alias._aliases.get_alias(message.guild, name):
                    return True
        custom = bot.get_cog("CustomCommands")
        if (
            custom
            and ctx.prefix
            and ctx.invoked_with
            and not await bot.cog_disabled_in_guild(custom, message.guild)
        ):
            return bool(
                await custom.config.guild(message.guild).commands.get_raw(
                    ctx.invoked_with, default=None
                )
            )
        return False

    async def handle(self, message):
        if message.guild is None or not self.cog._is_allowed(message.guild.id):
            return
        question = _question(message)
        if question is None or len(self._active) >= MAX_TEXT_CHANNELS:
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
        expires = asyncio.get_running_loop().time() + HISTORY_SECONDS

        async def permitted(history_used=False):
            return (
                await self._permitted(message, uncached_author, history_used)
                and self.cog._is_allowed(key[0])
                and self.channels.get(key) is room
                and asyncio.get_running_loop().time() < expires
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
            if not await permitted() or await self._is_command(message):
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
                _load_character, self.cog.directory, self.cog._http
            )
            if not await permitted() or not await self.cog._reserve_request():
                return
            if not await requester_permitted():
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
            turns = [turn for _, pair in room.history for turn in pair] if history_used else []
            reply = await engine.respond(character, [*turns, current])
            if not await requester_permitted(history_used):
                return
            # POST가 이미 수락됐을 수 있으므로 철회돼도 메시지 ID를 받을 기회를 남긴다.
            room.posting = True
            async with asyncio.timeout(DISCORD_TIMEOUT):
                posted = await message.channel.send(
                    reply.text, allowed_mentions=discord.AllowedMentions.none(), silent=True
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
                answer = Turn("캐릭터", datetime.now(timezone.utc).isoformat(), reply.text)
                room.history.append((expires, (current, answer)))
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
