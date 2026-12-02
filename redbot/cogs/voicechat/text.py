"""직접 멘션을 보낸 채널별로 캐릭터와 주고받은 짧은 대화만 기억한다."""

import asyncio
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


@dataclass
class _Conversation:
    # 다음 질문까지 포함해 엔진의 한도를 지키고 질문과 답을 항상 쌍으로 만료시킨다.
    history: deque = field(default_factory=lambda: deque(maxlen=(MAX_TURNS - 1) // 2))
    speaker_key: bytes = field(default_factory=lambda: os.urandom(16))
    task: asyncio.Task | None = None
    expiry: asyncio.TimerHandle | None = None


class TextMentions:
    def __init__(self, cog):
        self.cog = cog
        self.channels = {}

    def forget(self, guild_id=None):
        tasks = []
        for key, room in list(self.channels.items()):
            if guild_id is None or key[0] == guild_id:
                del self.channels[key]
                room.history.clear()
                if room.expiry:
                    room.expiry.cancel()
                if room.task and room.task is not asyncio.current_task():
                    room.task.cancel()
                    tasks.append(room.task)
        return tasks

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

    async def _permitted(self, message):
        channel, guild = message.channel, message.guild
        if (
            guild.unavailable
            or guild.me is None
            or guild.get_channel_or_thread(channel.id) is not channel
        ):
            return False
        if isinstance(channel, discord.Thread):
            if channel.parent is None or channel.archived or channel.locked:
                return False
        perms = channel.permissions_for(guild.me)
        if not perms.view_channel or (
            isinstance(channel, discord.Thread)
            and channel.is_private()
            and channel.me is None
            and not perms.manage_threads
        ):
            return False
        bot = self.cog.bot
        return not await bot.cog_disabled_in_guild(
            self.cog, guild
        ) and await bot.message_eligible_as_command(message)

    async def _dynamic_command(self, message):
        # Alias와 CustomCommands는 Red의 등록 명령 처리 후에 같은 이벤트를 받는다.
        bot = self.cog.bot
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
        if custom and not await bot.cog_disabled_in_guild(custom, message.guild):
            ctx = await bot.get_context(message)
            if ctx.prefix and ctx.invoked_with:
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
        if question is None:
            return
        key = (message.guild.id, message.channel.id)
        room = self.channels.get(key)
        if room is None:
            if len(self.channels) >= MAX_TEXT_CHANNELS:
                return
            room = self.channels[key] = _Conversation()
        if room.task is not None:
            return
        room.task = asyncio.current_task()
        expires = asyncio.get_running_loop().time() + HISTORY_SECONDS

        async def permitted():
            return (
                await self._permitted(message)
                and self.cog._is_allowed(key[0])
                and self.channels.get(key) is room
                and asyncio.get_running_loop().time() < expires
            )

        try:
            if not await permitted() or await self._dynamic_command(message):
                return
            character, engine = await asyncio.to_thread(
                _load_character, self.cog.directory, self.cog._http
            )
            if not await permitted() or not await self.cog._reserve_request():
                return
            if not await permitted():
                return
            self._expire(key, room)
            speaker = hashlib.blake2s(
                message.author.id.to_bytes(8, "big"), key=room.speaker_key, digest_size=5
            ).hexdigest()
            current = Turn(speaker, message.created_at.isoformat(), question)
            turns = [turn for _, pair in room.history for turn in pair]
            reply = await engine.respond(character, [*turns, current])
            if not await permitted():
                return
            await message.channel.send(
                reply.text, allowed_mentions=discord.AllowedMentions.none(), silent=True
            )
            if self.channels.get(key) is room:
                answer = Turn("캐릭터", datetime.now(timezone.utc).isoformat(), reply.text)
                room.history.append((expires, (current, answer)))
        except asyncio.CancelledError:
            if self.channels.get(key) is room:
                raise
        except (SettingsError, ServiceError, discord.HTTPException) as exc:
            log.warning("캐릭터 멘션 응답 실패 (%s)", type(exc).__name__)
        finally:
            room.task = None
            if self.channels.get(key) is room:
                self._expire(key, room)
