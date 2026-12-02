import asyncio
from itertools import count
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from redbot.cogs import voicechat
from redbot.cogs.voicechat import settings
from redbot.cogs.voicechat.services import MAX_TRANSCRIPT_CHARS, Reply


BOT_ID = 100000000000000001
OTHER_ID = BOT_ID + 1
MENTION = f"<@{BOT_ID}>"
PROFILE = "반말로 대답하는 도서관 사서"
REPLY = Reply("여기에 있어요. @everyone <@&100000000000000011>", "happy")


@pytest.fixture
async def chat(red, monkeypatch):
    red.owner_ids.add(7)
    owner = SimpleNamespace(author=discord.Object(id=7), send=AsyncMock())
    await voicechat.setup(red)
    cog = red.get_cog("VoiceChat")
    guild = MagicMock(spec=discord.Guild)
    guild.id, guild.owner_id, guild.unavailable = 123, 7, False
    guild.me = MagicMock(spec=discord.Member)
    guild.me.id, guild.me.bot = BOT_ID, True
    monkeypatch.setattr(red._connection, "user", guild.me)
    author = MagicMock(spec=discord.Member)
    author.id, author.guild, author.bot = 12, guild, False
    author.display_name = "독자"
    author._roles = []
    channels = {}

    def new_channel(channel_id, parent=None):
        channel = MagicMock(spec=discord.TextChannel if parent is None else discord.Thread)
        channel.guild, channel.id, channel.category = guild, channel_id, None
        channel.send = AsyncMock()
        perms = discord.Permissions(
            view_channel=True, send_messages=True, send_messages_in_threads=True
        )
        channel.permissions_for.return_value = perms
        if parent is not None:
            channel.parent, channel.parent_id = parent, parent.id
            channel.locked = channel.archived = False
            channel.is_private.return_value = False
        channels[channel_id] = channel
        return channel

    channel = new_channel(456)
    thread = new_channel(789, parent=channel)
    sibling = new_channel(790, parent=channel)
    guild.get_channel_or_thread.side_effect = channels.get
    guild.get_member.side_effect = {BOT_ID: guild.me, author.id: author}.get
    monkeypatch.setattr(red, "get_guild", lambda gid: guild if gid == guild.id else None)
    monkeypatch.setattr(red, "get_channel", channels.get)
    message_ids = count(discord.utils.time_snowflake(discord.utils.utcnow()))

    def message(content, *, target=channel):
        data = {"id": str(next(message_ids)), "type": 0, "content": content, "mention_roles": []}
        msg = discord.Message(state=red._connection, channel=target, data=data)
        msg.author = author
        msg.mentions = [guild.get_member(i) or discord.Object(id=i) for i in set(msg.raw_mentions)]
        return msg

    (cog.directory / "character.md").write_text(PROFILE, encoding="utf-8")
    secrets = cog.directory / "secrets"
    secrets.mkdir()
    (secrets / "openai.key").write_text("test-only", encoding="ascii")
    respond = AsyncMock(return_value=REPLY)
    monkeypatch.setattr(settings.CharacterEngine, "respond", respond)
    worker = MagicMock(side_effect=AssertionError("텍스트 멘션에서 음성 워커를 생성했습니다."))
    monkeypatch.setattr(settings, "WorkerClient", worker)
    try:
        yield SimpleNamespace(
            cog=cog,
            owner=owner,
            guild=guild,
            channel=channel,
            thread=thread,
            sibling=sibling,
            message=message,
            author=author,
            respond=respond,
            worker=worker,
        )
    finally:
        await red.remove_cog("VoiceChat")
        await cog.config.clear_all_globals()


async def test_character_profile_worker_independence_and_shared_reservation(chat):
    cog = chat.cog
    ask = cog.on_message_without_command
    await ask(chat.message(f"{MENTION} 아직 허용되기 전"))
    chat.respond.assert_not_awaited()
    await cog.allow.callback(cog, chat.owner, chat.guild.id)
    await cog.limit.callback(cog, chat.owner, 1)
    await ask(chat.message(f"<@!{BOT_ID}> 안녕?"))
    chat.respond.assert_awaited_once()
    character, turns = chat.respond.await_args.args
    assert character == PROFILE
    assert [turn.text for turn in turns] == ["안녕?"]
    chat.channel.send.assert_awaited_once()
    args, kwargs = chat.channel.send.await_args
    assert args == (REPLY.text,)
    assert kwargs["silent"] is True
    assert kwargs["allowed_mentions"].to_dict() == discord.AllowedMentions.none().to_dict()
    assert (await cog.config.budget())["used"] == 1
    assert not await cog._sessions.reserve_request()
    await ask(chat.message(f"{MENTION} 두 번째 질문"))
    assert chat.respond.await_count == 1
    chat.worker.assert_not_called()


@pytest.mark.parametrize(
    "case",
    [
        "ordinary",
        "later_mention",
        "leading_space",
        "other_bot",
        "repeat",
        "two_users",
        "role",
        "no_space",
        "unresolved",
        "empty",
        "oversized",
        "reply_ping",
        "bot",
        "webhook",
        "dm",
        "system",
    ],
)
async def test_only_an_explicit_human_question_is_accepted(chat, case):
    await chat.cog.allow.callback(chat.cog, chat.owner, chat.guild.id)
    contents = {
        "ordinary": "안녕하세요",
        "later_mention": f"질문 {MENTION}",
        "leading_space": f" {MENTION} 질문",
        "other_bot": f"<@{OTHER_ID}> 질문",
        "repeat": f"{MENTION} 질문 <@!{BOT_ID}>",
        "two_users": f"{MENTION} <@{OTHER_ID}> 질문",
        "role": f"{MENTION} <@&{OTHER_ID}> 질문",
        "no_space": f"{MENTION}질문",
        "empty": f"{MENTION}  ",
        "oversized": f"{MENTION} " + "가" * (MAX_TRANSCRIPT_CHARS + 1),
        "reply_ping": "답장으로 알림만 전송",
    }
    msg = chat.message(contents.get(case, f"{MENTION} 안녕하세요"))
    if case == "reply_ping":
        msg.type, msg.mentions = discord.MessageType.reply, [chat.guild.me]
    elif case == "bot":
        msg.author.bot = True
    elif case == "unresolved":
        msg.mentions = []
    elif case == "webhook":
        msg.webhook_id = OTHER_ID
    elif case == "dm":
        msg.guild = None
    elif case == "system":
        msg.type = discord.MessageType.pins_add
    await chat.cog.on_message_without_command(msg)
    chat.respond.assert_not_awaited()
    chat.channel.send.assert_not_awaited()
    assert (await chat.cog.config.budget())["used"] == 0


async def test_only_delivered_conversation_in_same_channel_or_thread_is_recalled(chat):
    cog = chat.cog
    await cog.allow.callback(cog, chat.owner, chat.guild.id)
    for target, content in (
        (chat.channel, f"{MENTION} 부모 채널"),
        (chat.thread, f"{MENTION} 스레드 첫 질문"),
        (chat.sibling, f"{MENTION} 이웃 스레드"),
        (chat.thread, "일반 대화"),
        (chat.thread, f"<@{OTHER_ID}> 다른 봇 대화"),
        (chat.thread, f"{MENTION} 스레드 후속 질문"),
    ):
        await cog.on_message_without_command(chat.message(content, target=target))
    assert chat.respond.await_count == 4
    for call, first in zip(chat.respond.await_args_list[:3], ["부모 채널", "스레드 첫 질문", "이웃 스레드"]):
        assert [turn.text for turn in call.args[1]] == [first]
    assert [turn.text for turn in chat.respond.await_args.args[1]] == [
        "스레드 첫 질문",
        REPLY.text,
        "스레드 후속 질문",
    ]
    chat.channel.history.assert_not_called()
    chat.thread.history.assert_not_called()


@pytest.mark.parametrize(
    "case",
    [
        "blocked_user",
        "ignored_parent",
        "disabled",
        "no_view",
        "no_send",
        "no_thread_send",
        "locked",
        "archived",
        "nonmember_private_thread",
        "uncached",
    ],
)
async def test_red_policy_and_discord_permissions_precede_paid_request(chat, case):
    cog, guild = chat.cog, chat.guild
    await cog.allow.callback(cog, chat.owner, guild.id)
    channel = chat.channel if case == "no_send" else chat.thread
    if case == "blocked_user":
        await cog.bot.add_to_blacklist([chat.author.id], guild=guild)
    elif case == "ignored_parent":
        await cog.bot._ignored_cache.set_ignored_channel(chat.channel, True)
    elif case == "disabled":
        await cog.bot._disabled_cog_cache.disable_cog_in_guild(cog.qualified_name, guild.id)
    elif case == "locked":
        channel.locked = True
    elif case == "archived":
        channel.archived = True
    elif case == "nonmember_private_thread":
        channel.is_private.return_value = True
        channel.me = None
    elif case == "uncached":
        guild.get_channel_or_thread.side_effect = lambda _: None
    else:
        permission = {
            "no_view": "view_channel",
            "no_send": "send_messages",
            "no_thread_send": "send_messages_in_threads",
        }[case]
        setattr(channel.permissions_for.return_value, permission, False)
    try:
        await cog.on_message_without_command(chat.message(f"{MENTION} 확인", target=channel))
        chat.respond.assert_not_awaited()
        channel.send.assert_not_awaited()
        assert (await cog.config.budget())["used"] == 0
    finally:
        if case == "blocked_user":
            await cog.bot.remove_from_blacklist([chat.author.id], guild=guild)
        elif case == "ignored_parent":
            await cog.bot._ignored_cache.set_ignored_channel(chat.channel, False)
        elif case == "disabled":
            await cog.bot._disabled_cog_cache.enable_cog_in_guild(cog.qualified_name, guild.id)


async def test_revoke_and_reallow_discards_pending_reply_and_history(chat):
    cog = chat.cog
    await cog.allow.callback(cog, chat.owner, chat.guild.id)
    await cog.on_message_without_command(chat.message(f"{MENTION} 이전 대화"))
    entered, release = asyncio.Event(), asyncio.Event()

    async def delayed(*args):
        entered.set()
        await release.wait()
        return REPLY

    chat.respond.side_effect = delayed
    task = asyncio.create_task(cog.on_message_without_command(chat.message(f"{MENTION} 처리 중")))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        await cog.revoke.callback(cog, chat.owner, chat.guild.id)
        await cog.allow.callback(cog, chat.owner, chat.guild.id)
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 3)
    assert chat.channel.send.await_count == 1
    chat.respond.side_effect = None
    await cog.on_message_without_command(chat.message(f"{MENTION} 새 대화"))
    assert [turn.text for turn in chat.respond.await_args.args[1]] == ["새 대화"]


async def test_mention_prefix_command_uses_red_command_dispatch(chat, monkeypatch):
    cog, bot = chat.cog, chat.cog.bot
    await cog.allow.callback(cog, chat.owner, chat.guild.id)
    monkeypatch.setattr(bot, "command_prefix", [f"{MENTION} "])
    invoke, dispatch = AsyncMock(), MagicMock()
    monkeypatch.setattr(bot, "invoke", invoke)
    monkeypatch.setattr(bot, "dispatch", dispatch)
    assert ("on_message_without_command", cog.on_message_without_command) in cog.get_listeners()
    assert all(event != "on_message" for event, _ in cog.get_listeners())
    await bot.process_commands(chat.message(f"{MENTION} voicechat limit"))
    assert invoke.await_args.args[0].command is cog.voicechat
    dispatch.assert_not_called()
    question = chat.message(f"{MENTION} 질문")
    await bot.process_commands(question)
    dispatch.assert_called_once_with("message_without_command", question)


@pytest.mark.parametrize("kind", ["Alias", "CustomCommands"])
async def test_mention_prefix_dynamic_command_has_priority_only_when_active(
    chat, kind, monkeypatch
):
    from redbot.cogs.alias import Alias
    from redbot.cogs.customcom import CustomCommands

    cog, bot = chat.cog, chat.cog.bot
    await cog.allow.callback(cog, chat.owner, chat.guild.id)
    dynamic = Alias(bot) if kind == "Alias" else CustomCommands(bot)
    await bot.add_cog(dynamic)
    try:
        question = chat.message(f"{MENTION} 책추천")
        ctx = SimpleNamespace(guild=chat.guild, author=chat.author, message=question, cog=dynamic)
        if kind == "Alias":
            await dynamic._aliases.add_alias(ctx, "책추천", "help")
        else:
            await dynamic.commandobj.create(ctx, "책추천", response="추천 도서")
        prefixes = AsyncMock(return_value=[f"{MENTION} ", "!"])
        monkeypatch.setattr(bot, "command_prefix", prefixes)
        await cog.on_message_without_command(question)
        chat.respond.assert_not_awaited()
        prefixes.return_value = ["!"]
        await cog.on_message_without_command(chat.message(f"{MENTION} 책추천"))
        assert chat.respond.await_count == 1
        prefixes.return_value = [f"{MENTION} "]
        await bot._disabled_cog_cache.disable_cog_in_guild(kind, chat.guild.id)
        await cog.on_message_without_command(chat.message(f"{MENTION} 책추천"))
        assert chat.respond.await_count == 2
    finally:
        await bot._disabled_cog_cache.enable_cog_in_guild(kind, chat.guild.id)
        await bot.remove_cog(kind)


@pytest.mark.parametrize("status", [discord.Forbidden, discord.NotFound])
async def test_discord_send_failure_spends_reservation_and_does_not_seed_history(chat, status):
    cog = chat.cog
    await cog.allow.callback(cog, chat.owner, chat.guild.id)
    chat.channel.send.side_effect = status(MagicMock(), "테스트 전송 실패")
    await cog.on_message_without_command(chat.message(f"{MENTION} 게시 실패"))
    chat.channel.send.side_effect = None
    await cog.on_message_without_command(chat.message(f"{MENTION} 새 질문"))
    assert (await cog.config.budget())["used"] == 2
    assert [turn.text for turn in chat.respond.await_args.args[1]] == ["새 질문"]


async def test_channel_removed_while_engine_busy_blocks_send_and_concurrent_request(chat):
    cog = chat.cog
    await cog.allow.callback(cog, chat.owner, chat.guild.id)
    entered, release = asyncio.Event(), asyncio.Event()

    async def delayed(*args):
        entered.set()
        await release.wait()
        return REPLY

    chat.respond.side_effect = delayed
    running = asyncio.create_task(cog.on_message_without_command(chat.message(f"{MENTION} 첫 요청")))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        await cog.on_message_without_command(chat.message(f"{MENTION} 동시 요청"))
        chat.guild.get_channel_or_thread.side_effect = lambda _: None
    finally:
        release.set()
        await asyncio.wait_for(running, 3)
    chat.respond.assert_awaited_once()
    assert (await cog.config.budget())["used"] == 1
    chat.channel.send.assert_not_awaited()


async def test_channel_capacity_and_expiry_release_history_without_new_message(chat, monkeypatch):
    from redbot.cogs.voicechat import text

    cog = chat.cog
    await cog.allow.callback(cog, chat.owner, chat.guild.id)
    monkeypatch.setattr(text, "MAX_TEXT_CHANNELS", 1)
    monkeypatch.setattr(text, "HISTORY_SECONDS", 0.5)
    await cog.on_message_without_command(chat.message(f"{MENTION} 사라질 질문"))
    await cog.on_message_without_command(chat.message(f"{MENTION} 다른 채널", target=chat.thread))
    chat.thread.send.assert_not_awaited()
    chat.respond.assert_awaited_once()
    async with asyncio.timeout(3):
        while cog._text.channels:
            await asyncio.sleep(0.02)
    await cog.on_message_without_command(chat.message(f"{MENTION} 다음 질문", target=chat.thread))
    assert [turn.text for turn in chat.respond.await_args.args[1]] == ["다음 질문"]
    chat.thread.send.assert_awaited_once()


async def test_oldest_question_and_reply_are_trimmed_together(chat):
    from redbot.cogs.voicechat.session import MAX_TURNS

    cog = chat.cog
    await cog.allow.callback(cog, chat.owner, chat.guild.id)
    for i in range(MAX_TURNS):
        await cog.on_message_without_command(chat.message(f"{MENTION} 질문 {i}"))
    turns = chat.respond.await_args.args[1]
    assert len(turns) <= MAX_TURNS
    assert [turn.text for turn in turns[1::2]] == [REPLY.text] * (len(turns) // 2)
    assert [turn.text for turn in turns[::2]] == [
        f"질문 {i}" for i in range(MAX_TURNS - (len(turns) // 2 + 1), MAX_TURNS)
    ]
