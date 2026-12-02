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
            view_channel=True,
            read_message_history=True,
            send_messages=True,
            send_messages_in_threads=True,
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
    ask = cog.on_message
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
    await chat.cog.on_message(msg)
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
        await cog.on_message(chat.message(content, target=target))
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
        channel.fetch_member.side_effect = discord.NotFound(MagicMock(status=404), "미가입")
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
        await cog.on_message(chat.message(f"{MENTION} 확인", target=channel))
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


async def test_private_thread_gateway_sync_removal_and_rejoin(chat, monkeypatch):
    cog, guild = chat.cog, chat.guild
    state = guild._state = cog.bot._connection
    monkeypatch.setattr(state._intents, "members", True)
    monkeypatch.setitem(state._guilds, guild.id, guild)
    guild._threads = {}
    guild._clear_threads.side_effect = guild._threads.clear
    guild._store_thread.side_effect = lambda data: discord.Guild._store_thread(guild, data)
    guild.get_channel.return_value = chat.channel
    guild.get_thread.side_effect = guild._threads.get
    guild.get_channel_or_thread.side_effect = guild._threads.get
    events = []
    monkeypatch.setattr(state, "dispatch", lambda event, *args: events.append((event, args)))
    monkeypatch.setattr(
        discord.Thread, "permissions_for", lambda t, m: t.parent.permissions_for(m)
    )
    post = AsyncMock()
    monkeypatch.setattr(discord.Thread, "send", post)
    data = {
        "id": str(chat.thread.id),
        "parent_id": str(chat.channel.id),
        "owner_id": str(chat.author.id),
        "name": "독서모임",
        "type": discord.ChannelType.private_thread.value,
        "message_count": 0,
        "member_count": 2,
        "thread_metadata": {
            "archived": False,
            "auto_archive_duration": 60,
            "archive_timestamp": "2025-01-01T00:00:00Z",
        },
    }
    member = {
        "id": data["id"],
        "user_id": str(BOT_ID),
        "join_timestamp": data["thread_metadata"]["archive_timestamp"],
        "flags": 0,
    }
    lookup = AsyncMock(return_value=member)
    monkeypatch.setattr(state.http, "get_thread_member", lookup)
    sync = {"guild_id": str(guild.id), "threads": [data], "members": [member]}
    update = {"guild_id": str(guild.id), "id": data["id"], "member_count": 1}

    async def gateway(parser, payload):
        parser(payload)
        for event, args in events:
            for name, handler in cog.get_listeners():
                if name == f"on_{event}":
                    await handler(*args)
        events.clear()

    def ask(text):
        thread = guild.get_thread(chat.thread.id)
        return cog.on_message(chat.message(f"{MENTION} {text}", target=thread))

    await cog.allow.callback(cog, chat.owner, guild.id)
    await gateway(state.parse_thread_list_sync, sync)
    thread = guild.get_thread(chat.thread.id)
    assert thread.me is None and [m.id for m in thread.members] == [BOT_ID]
    await ask("첫 대화")
    await ask("이어서")
    lookup.assert_awaited_once_with(thread.id, BOT_ID)
    assert [t.text for t in chat.respond.await_args.args[1]] == ["첫 대화", REPLY.text, "이어서"]

    # 기존 ID의 객체를 교체하는 목록 동기화는 thread_join을 별도로 내보내지 않는다.
    await gateway(state.parse_thread_list_sync, sync)
    thread = guild.get_thread(thread.id)
    await ask("동기화 뒤")
    assert lookup.await_count == 2
    assert [t.text for t in chat.respond.await_args.args[1]] == ["동기화 뒤"]
    await gateway(state.parse_thread_member_update, {**member, "guild_id": str(guild.id)})
    entered = asyncio.Event()

    async def generating(*args):
        entered.set()
        await asyncio.Event().wait()

    chat.respond.side_effect = generating
    pending = asyncio.create_task(ask("처리 중"))
    await asyncio.wait_for(entered.wait(), 3)
    await gateway(
        state.parse_thread_members_update, {**update, "removed_member_ids": [str(BOT_ID)]}
    )
    await asyncio.wait_for(pending, 3)
    assert thread.me.id == BOT_ID and thread.members and guild.get_thread(thread.id) is thread
    assert post.await_count == 3
    lookup.side_effect = discord.NotFound(MagicMock(status=404), "퇴장")
    chat.respond.side_effect = None
    await ask("퇴장 뒤")
    await cog.bot.remove_cog("VoiceChat")
    await voicechat.setup(cog.bot)
    cog = cog.bot.get_cog("VoiceChat")
    chat.channel.permissions_for.return_value.manage_threads = True
    await ask("재로드한 관리자 봇")
    assert chat.respond.await_count == 4 and (await cog.config.budget())["used"] == 4
    lookup.side_effect = None
    await gateway(state.parse_thread_members_update, {**update, "added_members": [member]})
    await ask("재가입 뒤")
    assert lookup.await_count == 5
    assert [t.text for t in chat.respond.await_args.args[1]] == ["재가입 뒤"]
    assert post.await_count == 4


@pytest.mark.parametrize("stage", ["reservation", "engine", "post"])
async def test_private_thread_requester_departure_without_thread_member_cache(
    chat, monkeypatch, stage
):
    cog, guild, thread = chat.cog, chat.guild, chat.thread
    thread.is_private.return_value = True
    thread.fetch_member.return_value = guild.me
    thread._pop_member.return_value = chat.sibling._pop_member.return_value = None
    guild.get_thread.side_effect = {thread.id: thread, chat.sibling.id: chat.sibling}.get
    state = cog.bot._connection
    monkeypatch.setattr(state._intents, "members", True)
    monkeypatch.setitem(state._guilds, guild.id, guild)
    dispatch = MagicMock()
    monkeypatch.setattr(state, "dispatch", dispatch)

    async def remove(target, *user_ids):
        state.parse_thread_members_update(
            {
                "guild_id": str(guild.id),
                "id": str(target.id),
                "member_count": 1,
                "removed_member_ids": [str(uid) for uid in user_ids],
            }
        )
        # 2.7.1은 캐시되지 않은 각 퇴장자에 대해 같은 원시 페이로드를 전달한다.
        assert len(dispatch.call_args_list) == len(user_ids)
        for call in dispatch.call_args_list:
            event, payload = call.args
            assert event == "raw_thread_member_remove"
            for handler in cog.bot.extra_events[f"on_{event}"]:
                await handler(payload)
        dispatch.reset_mock()

    def ask(target, text):
        return cog.on_message(chat.message(f"{MENTION} {text}", target=target))

    await cog.allow.callback(cog, chat.owner, guild.id)
    await ask(thread, "기존 질문")
    await ask(chat.sibling, "이웃 질문")
    started, release = asyncio.Event(), asyncio.Event()
    posted = AsyncMock(spec=discord.Message)

    async def wait(*args, **kwargs):
        started.set()
        await release.wait()
        return {"reservation": True, "engine": REPLY, "post": posted}[stage]

    with monkeypatch.context() as waiting:
        if stage == "reservation":
            waiting.setattr(cog, "_reserve_request", wait)
        elif stage == "engine":
            waiting.setattr(chat.respond, "side_effect", wait)
        else:
            waiting.setattr(thread.send, "side_effect", wait)
        pending = asyncio.create_task(ask(thread, "진행 중"))
        try:
            await asyncio.wait_for(started.wait(), 3)
            await remove(chat.sibling, chat.author.id)
            await remove(thread, OTHER_ID)
            assert (guild.id, thread.id) in cog._text.channels
            await remove(thread, OTHER_ID, chat.author.id)
            assert (guild.id, thread.id) not in cog._text.channels
        finally:
            release.set()
            await asyncio.wait_for(pending, 3)
    assert (await cog.config.budget())["used"] == (2 if stage == "reservation" else 3)
    assert chat.respond.await_count == (2 if stage == "reservation" else 3)
    assert thread.send.await_count == (2 if stage == "post" else 1)
    if stage == "post":
        posted.delete.assert_awaited_once_with()
    await ask(thread, "재가입 뒤")
    assert [t.text for t in chat.respond.await_args.args[1]] == ["재가입 뒤"]
    await ask(chat.sibling, "이어서")
    assert [t.text for t in chat.respond.await_args.args[1]] == ["이웃 질문", REPLY.text, "이어서"]
    assert [call.args for call in thread.fetch_member.await_args_list] == [(BOT_ID,), (BOT_ID,)]


async def test_private_thread_lookup_only_for_permitted_questions_and_current_membership(
    chat, monkeypatch
):
    cog, thread = chat.cog, chat.thread
    thread.is_private.return_value = True
    entered, release = asyncio.Event(), asyncio.Event()

    async def lookup(_):
        entered.set()
        await release.wait()
        return chat.guild.me

    thread.fetch_member.side_effect = lookup
    question = chat.message(f"{MENTION} 질문", target=thread)
    await cog.on_message(question)
    await cog.allow.callback(cog, chat.owner, chat.guild.id)
    monkeypatch.setattr(cog.bot, "command_prefix", [f"{MENTION} "])
    await cog.on_message(chat.message(f"{MENTION} voicechat", target=thread))
    await cog.bot.add_to_blacklist([chat.author.id], guild=chat.guild)
    try:
        await cog.on_message(question)
    finally:
        await cog.bot.remove_from_blacklist([chat.author.id], guild=chat.guild)
    with monkeypatch.context() as changed:

        async def lose_permission(_):
            thread.permissions_for.return_value.send_messages_in_threads = False
            return False

        changed.setattr(cog._text, "_is_command", lose_permission)
        await cog.on_message(question)
        thread.permissions_for.return_value.send_messages_in_threads = True
    thread.fetch_member.assert_not_awaited()
    pending = asyncio.create_task(cog.on_message(question))
    await asyncio.wait_for(entered.wait(), 3)
    await cog.on_thread_membership_change(thread)
    release.set()
    await asyncio.wait_for(pending, 3)
    chat.respond.assert_not_awaited()
    assert (await cog.config.budget())["used"] == 0


@pytest.mark.parametrize(
    ("stage", "denial", "checks", "generated", "sent"),
    [
        ("reservation", "wrong_id", 1, False, False),
        ("reservation", "forbidden", 1, False, False),
        ("engine", "missing", 2, True, False),
        ("post", "missing", 3, True, True),
        (None, None, 3, True, True),
    ],
)
async def test_private_thread_author_checks_without_members_intent(
    chat, monkeypatch, stage, denial, checks, generated, sent
):
    cog, thread = chat.cog, chat.thread
    monkeypatch.setattr(cog.bot._connection._intents, "members", False)
    thread.is_private.return_value = True
    await cog.allow.callback(cog, chat.owner, chat.guild.id)
    started, release = asyncio.Event(), asyncio.Event()
    present = True
    posted = AsyncMock(spec=discord.Message)
    reserve = cog._reserve_request

    async def pause(at):
        if stage == at:
            started.set()
            await release.wait()

    async def reservation():
        reserved = await reserve()
        await pause("reservation")
        return reserved

    async def generate(*args):
        await pause("engine")
        return REPLY

    async def post(*args, **kwargs):
        await pause("post")
        return posted

    async def lookup(user_id):
        if user_id == BOT_ID:
            return chat.guild.me
        assert user_id == chat.author.id
        if present:
            return chat.author
        if denial == "wrong_id":
            return discord.Object(id=OTHER_ID)
        error = discord.NotFound if denial == "missing" else discord.Forbidden
        raise error(MagicMock(status=404 if denial == "missing" else 403), "가입 확인 실패")

    monkeypatch.setattr(cog, "_reserve_request", reservation)
    thread.fetch_member.side_effect = lookup
    chat.respond.side_effect = generate
    thread.send.side_effect = post
    pending = asyncio.create_task(cog.on_message(chat.message(f"{MENTION} 질문", target=thread)))
    try:
        if stage:
            await asyncio.wait_for(started.wait(), 3)
            present = False
    finally:
        release.set()
        await asyncio.wait_for(pending, 3)
    expected_ids = [BOT_ID] + [chat.author.id] * checks
    assert [call.args[0] for call in thread.fetch_member.await_args_list] == expected_ids
    assert chat.respond.await_count == int(generated)
    assert thread.send.await_count == int(sent)
    assert posted.delete.await_count == int(stage == "post")
    assert bool(cog._text.channels) == (stage is None)


@pytest.mark.parametrize("change", ["discord_permission", "red_blocklist"])
async def test_private_thread_author_lookup_rechecks_current_access(chat, monkeypatch, change):
    cog, thread = chat.cog, chat.thread
    monkeypatch.setattr(cog.bot._connection._intents, "members", False)
    thread.is_private.return_value = True
    await cog.allow.callback(cog, chat.owner, chat.guild.id)
    entered, release = asyncio.Event(), asyncio.Event()

    async def lookup(uid):
        if uid == BOT_ID:
            return chat.guild.me
        entered.set()
        await release.wait()
        return chat.author

    thread.fetch_member.side_effect = lookup
    pending = asyncio.create_task(cog.on_message(chat.message(f"{MENTION} 질문", target=thread)))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        if change == "discord_permission":
            thread.permissions_for.return_value.send_messages_in_threads = False
        else:
            await cog.bot.add_to_blacklist([chat.author.id], guild=chat.guild)
        release.set()
        await asyncio.wait_for(pending, 3)
        chat.respond.assert_not_awaited()
        thread.send.assert_not_awaited()
    finally:
        release.set()
        if change == "red_blocklist":
            await cog.bot.remove_from_blacklist([chat.author.id], guild=chat.guild)


async def test_revoke_and_reallow_discards_pending_reply_and_history(chat):
    cog = chat.cog
    await cog.allow.callback(cog, chat.owner, chat.guild.id)
    await cog.on_message(chat.message(f"{MENTION} 이전 대화"))
    entered, release = asyncio.Event(), asyncio.Event()

    async def delayed(*args):
        entered.set()
        await release.wait()
        return REPLY

    chat.respond.side_effect = delayed
    task = asyncio.create_task(cog.on_message(chat.message(f"{MENTION} 처리 중")))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        await cog.revoke.callback(cog, chat.owner, chat.guild.id)
        await cog.allow.callback(cog, chat.owner, chat.guild.id)
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 3)
    assert chat.channel.send.await_count == 1
    chat.respond.side_effect = None
    await cog.on_message(chat.message(f"{MENTION} 새 대화"))
    assert [turn.text for turn in chat.respond.await_args.args[1]] == ["새 대화"]


async def test_mention_prefix_command_uses_red_command_dispatch(chat, monkeypatch):
    from redbot.core.core_commands import Core

    cog, bot = chat.cog, chat.cog.bot
    await cog.allow.callback(cog, chat.owner, chat.guild.id)
    await bot.add_cog(Core(bot))
    invoke = AsyncMock()
    monkeypatch.setattr(bot, "invoke", invoke)
    try:
        for prefix, content, expected in (
            (f"{MENTION} ", f"{MENTION} voicechat limit", "voicechat"),
            ("!", f"<@!{BOT_ID}> licenceinfo", "licenseinfo"),
            ("!", f"{MENTION} mydata whatdata", "mydata"),
        ):
            monkeypatch.setattr(bot, "command_prefix", [prefix])
            msg = chat.message(content)
            await bot.process_commands(msg)
            assert invoke.await_args.args[0].command is bot.get_command(expected)
            await cog.on_message(msg)
        chat.respond.assert_not_awaited()
        assert (await cog.config.budget())["used"] == 0
    finally:
        await bot.remove_cog("Core")


async def test_alias_copy_with_missing_target_is_never_a_character_question(chat, monkeypatch):
    from redbot.cogs.alias import Alias

    cog, bot = chat.cog, chat.cog.bot
    await cog.allow.callback(cog, chat.owner, chat.guild.id)
    await bot._async_setup_hook()
    alias = Alias(bot)
    await bot.add_cog(alias)
    original = chat.message(f"{MENTION} 이전별칭")
    ctx = SimpleNamespace(guild=chat.guild, author=chat.author)
    try:
        await alias._aliases.add_alias(ctx, "이전별칭", "help")
        bot.remove_command("help")
        monkeypatch.setattr(bot, "command_prefix", AsyncMock(return_value=[f"{MENTION} "]))
        monkeypatch.setattr(bot._connection, "_messages", None)
        invoke = AsyncMock()
        monkeypatch.setattr(bot, "invoke", invoke)
        tasks = []

        def schedule(coro, event, *args, **kwargs):
            task = asyncio.create_task(coro(*args, **kwargs))
            tasks.append(task)
            return task

        monkeypatch.setattr(bot, "_schedule_event", schedule)

        async def receive(msg):
            bot.dispatch("message", msg)
            while tasks:
                batch = tasks.copy()
                tasks.clear()
                await asyncio.gather(*batch)

        await receive(original)
        first, expanded = [call.args[0].message for call in invoke.await_args_list]
        assert first is original and expanded is not original and expanded.id == original.id
        assert expanded.content == f"{MENTION} help"
        chat.respond.assert_not_awaited()
        assert (await cog.config.budget())["used"] == 0
        await receive(chat.message(f"{MENTION} 실제 질문"))
        assert [turn.text for turn in chat.respond.await_args.args[1]] == ["실제 질문"]
    finally:
        await bot.remove_cog("Alias")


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
        await cog.on_message(question)
        chat.respond.assert_not_awaited()
        prefixes.return_value = ["!"]
        await cog.on_message(chat.message(f"{MENTION} 책추천"))
        assert chat.respond.await_count == 1
        prefixes.return_value = [f"{MENTION} "]
        await bot._disabled_cog_cache.disable_cog_in_guild(kind, chat.guild.id)
        await cog.on_message(chat.message(f"{MENTION} 책추천"))
        assert chat.respond.await_count == 2
    finally:
        await bot._disabled_cog_cache.enable_cog_in_guild(kind, chat.guild.id)
        await bot.remove_cog(kind)


@pytest.mark.parametrize("status", [discord.Forbidden, discord.NotFound])
async def test_discord_send_failure_spends_reservation_and_does_not_seed_history(chat, status):
    cog = chat.cog
    await cog.allow.callback(cog, chat.owner, chat.guild.id)
    chat.channel.send.side_effect = status(MagicMock(), "테스트 전송 실패")
    await cog.on_message(chat.message(f"{MENTION} 게시 실패"))
    chat.channel.send.side_effect = None
    await cog.on_message(chat.message(f"{MENTION} 새 질문"))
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
    running = asyncio.create_task(cog.on_message(chat.message(f"{MENTION} 첫 요청")))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        await cog.on_message(chat.message(f"{MENTION} 동시 요청"))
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
    await cog.on_message(chat.message(f"{MENTION} 사라질 질문"))
    await cog.on_message(chat.message(f"{MENTION} 다른 채널", target=chat.thread))
    chat.thread.send.assert_not_awaited()
    chat.respond.assert_awaited_once()
    async with asyncio.timeout(3):
        while cog._text.channels:
            await asyncio.sleep(0.02)
    await cog.on_message(chat.message(f"{MENTION} 다음 질문", target=chat.thread))
    assert [turn.text for turn in chat.respond.await_args.args[1]] == ["다음 질문"]
    chat.thread.send.assert_awaited_once()


@pytest.mark.parametrize(
    ("action", "delete_error"),
    [
        ("revoke", None),
        ("unload", None),
        ("revoke_then_unload", None),
        ("delete", None),
        ("revoke", discord.NotFound),
        ("revoke", discord.Forbidden),
    ],
)
async def test_invalidation_removes_late_discord_post(chat, action, delete_error):
    cog = chat.cog
    await cog.allow.callback(cog, chat.owner, chat.guild.id)
    accepted, release = asyncio.Event(), asyncio.Event()
    posted = AsyncMock(spec=discord.Message)
    if delete_error:
        posted.delete.side_effect = delete_error(MagicMock(), "삭제 실패 대역")

    async def send(*args, **kwargs):
        accepted.set()
        await release.wait()
        return posted

    chat.channel.send.side_effect = send
    request = asyncio.create_task(cog._text.handle(chat.message(f"{MENTION} 전송 중")))
    await asyncio.wait_for(accepted.wait(), 3)
    if action == "revoke":
        invalidation = cog.revoke.callback(cog, chat.owner, chat.guild.id)
    elif action in ("unload", "revoke_then_unload"):
        if action == "revoke_then_unload":
            await cog.revoke.callback(cog, chat.owner, chat.guild.id)
        invalidation = cog.bot.remove_cog("VoiceChat")
    else:
        invalidation = cog.red_delete_data_for_user(
            requester="user_strict", user_id=chat.author.id
        )
    invalidate = asyncio.create_task(invalidation)
    try:
        async with asyncio.timeout(3):
            while cog._text.channels or (action == "revoke_then_unload" and not cog._closing):
                await asyncio.sleep(0)
        if action != "revoke":
            assert not invalidate.done()
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(request, invalidate), 3)
    posted.delete.assert_awaited_once_with()
    chat.channel.send.assert_awaited_once()
    assert not cog._text.channels and not cog._text._active


async def test_lost_discord_post_response_is_not_retried(chat, monkeypatch):
    from redbot.cogs.voicechat import text

    cog = chat.cog
    await cog.allow.callback(cog, chat.owner, chat.guild.id)
    monkeypatch.setattr(text, "DISCORD_TIMEOUT", 0.05)

    async def no_response(*args, **kwargs):
        await asyncio.Event().wait()

    chat.channel.send.side_effect = no_response
    await asyncio.wait_for(cog._text.handle(chat.message(f"{MENTION} 게시 확인 불가")), 3)
    chat.channel.send.assert_awaited_once()
    assert not cog._text.channels and not cog._text._active


async def test_delete_request_clears_derived_text_and_pending_use_only_in_affected_rooms(chat):
    cog = chat.cog
    await cog.allow.callback(cog, chat.owner, chat.guild.id)
    other = MagicMock(spec=discord.Member)
    other.id, other.guild, other.bot, other._roles = OTHER_ID, chat.guild, False, []
    chat.guild.get_member.side_effect = {
        chat.author.id: chat.author,
        other.id: other,
        BOT_ID: chat.guild.me,
    }.get

    async def ask_other(target, content):
        msg = chat.message(f"{MENTION} {content}", target=target)
        msg.author = other
        await cog._text.handle(msg)

    await cog._text.handle(chat.message(f"{MENTION} 삭제 대상"))
    for i in range(10):
        await ask_other(chat.channel, f"앞 대화를 인용해 줘 {i}")
    await ask_other(chat.thread, "관련 없는 기억")
    entered = asyncio.Event()

    async def wait_for_deletion(*args):
        entered.set()
        await asyncio.Event().wait()

    chat.respond.side_effect = wait_for_deletion
    request = asyncio.create_task(ask_other(chat.channel, "처리 중"))
    await asyncio.wait_for(entered.wait(), 3)
    await asyncio.wait_for(
        cog.red_delete_data_for_user(requester="user_strict", user_id=chat.author.id), 3
    )
    assert request.done() and chat.channel.send.await_count == 11
    chat.respond.side_effect = None
    await ask_other(chat.channel, "새 질문")
    assert [turn.text for turn in chat.respond.await_args.args[1]] == ["새 질문"]
    await ask_other(chat.thread, "기존 질문")
    assert [turn.text for turn in chat.respond.await_args.args[1]] == [
        "관련 없는 기억",
        REPLY.text,
        "기존 질문",
    ]


async def test_participant_limit_resets_derived_text_alongside_its_tags(chat, monkeypatch):
    from redbot.cogs.voicechat import text

    cog = chat.cog
    await cog.allow.callback(cog, chat.owner, chat.guild.id)
    await cog._text.handle(chat.message(f"{MENTION} 첫 사람"))
    monkeypatch.setattr(text, "MAX_TURNS", 1)
    msg = chat.message(f"{MENTION} 두 번째 사람")
    other = MagicMock(spec=discord.Member)
    other.id, other.guild, other.bot, other._roles = OTHER_ID, chat.guild, False, []
    msg.author = other
    chat.guild.get_member.side_effect = {BOT_ID: chat.guild.me, OTHER_ID: other}.get
    await cog._text.handle(msg)
    assert [turn.text for turn in chat.respond.await_args.args[1]] == ["두 번째 사람"]
    await cog.red_delete_data_for_user(requester="user_strict", user_id=chat.author.id)
    room = cog._text.channels[chat.guild.id, chat.channel.id]
    assert len(room.participants) == len(room.history) == 1


async def test_oldest_question_and_reply_are_trimmed_together(chat):
    from redbot.cogs.voicechat.session import MAX_TURNS

    cog = chat.cog
    await cog.allow.callback(cog, chat.owner, chat.guild.id)
    for i in range(MAX_TURNS):
        await cog.on_message(chat.message(f"{MENTION} 질문 {i}"))
    turns = chat.respond.await_args.args[1]
    assert len(turns) <= MAX_TURNS
    assert [turn.text for turn in turns[1::2]] == [REPLY.text] * (len(turns) // 2)
    assert [turn.text for turn in turns[::2]] == [
        f"질문 {i}" for i in range(MAX_TURNS - (len(turns) // 2 + 1), MAX_TURNS)
    ]


@pytest.mark.parametrize("stage", ["engine", "send"])
@pytest.mark.parametrize(
    "change", ["archived", "deleted", "left", "bot_cannot_send", "author_cannot_view"]
)
async def test_current_channel_and_member_access_after_red_policy_wait(
    chat, monkeypatch, stage, change
):
    cog, channel = chat.cog, chat.thread
    await cog.allow.callback(cog, chat.owner, chat.guild.id)
    bot_perms = discord.Permissions.all()
    author_perms = discord.Permissions.all()
    channel.permissions_for.side_effect = (
        lambda member: bot_perms if member is chat.guild.me else author_perms
    )
    boundary, entered, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    reserve = cog._reserve_request
    member_allowed = cog.bot.allowed_by_whitelist_blacklist

    async def mark_reservation():
        result = await reserve()
        if stage == "engine":
            boundary.set()
        return result

    async def answer(*args):
        if stage == "send":
            boundary.set()
        return REPLY

    async def wait_after_policy(*args, **kwargs):
        allowed = await member_allowed(*args, **kwargs)
        if boundary.is_set():
            entered.set()
            await release.wait()
        return allowed

    monkeypatch.setattr(cog, "_reserve_request", mark_reservation)
    monkeypatch.setattr(cog.bot, "allowed_by_whitelist_blacklist", wait_after_policy)
    chat.respond.side_effect = answer
    running = asyncio.create_task(cog.on_message(chat.message(f"{MENTION} 질문", target=channel)))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        if change == "archived":
            channel.archived = True
        elif change == "deleted":
            chat.guild.get_channel_or_thread.side_effect = lambda _: None
        elif change == "left":
            chat.guild.get_member.side_effect = {BOT_ID: chat.guild.me}.get
        elif change == "bot_cannot_send":
            bot_perms.send_messages_in_threads = False
        else:
            author_perms.view_channel = False
    finally:
        release.set()
        await asyncio.wait_for(running, 3)
    assert chat.respond.await_count == (0 if stage == "engine" else 1)
    channel.send.assert_not_awaited()


@pytest.mark.parametrize("denied", ["reader", "bot", "uncached_reader"])
async def test_followup_without_history_permission_sends_only_current_question(chat, denied):
    cog = chat.cog
    await cog.allow.callback(cog, chat.owner, chat.guild.id)
    await cog.on_message(chat.message(f"{MENTION} 이전 사람의 문장"))
    question = chat.message(f"{MENTION} 제 질문")
    reader = MagicMock(spec=discord.Member)
    reader.id, reader.guild, reader.bot = 13, chat.guild, False
    reader._roles = []
    question.author = reader
    cached = {chat.author.id: chat.author, BOT_ID: chat.guild.me}
    if denied != "uncached_reader":
        cached[reader.id] = reader
    chat.guild.get_member.side_effect = cached.get
    restricted = discord.Permissions(view_channel=True, send_messages=True)
    everyone = discord.Permissions.all()
    target = {"reader": reader, "bot": chat.guild.me, "uncached_reader": None}[denied]
    chat.channel.permissions_for.side_effect = (
        lambda member: restricted if member is target else everyone
    )

    async def repeat_first(character, turns):
        return Reply(turns[0].text, "neutral")

    chat.respond.side_effect = repeat_first
    await cog.on_message(question)
    assert [turn.text for turn in chat.respond.await_args.args[1]] == ["제 질문"]
    assert chat.channel.send.await_args.args == ("제 질문",)


@pytest.mark.parametrize("lose_access", ["reader", "bot"])
async def test_history_permission_lost_during_final_red_policy_blocks_reply(
    chat, monkeypatch, lose_access
):
    cog = chat.cog
    await cog.allow.callback(cog, chat.owner, chat.guild.id)
    await cog.on_message(chat.message(f"{MENTION} 읽기 제한 정보"))
    permitted = discord.Permissions.all()
    restricted = discord.Permissions.all()
    target = chat.author if lose_access == "reader" else chat.guild.me
    chat.channel.permissions_for.side_effect = (
        lambda member: restricted if member is target else permitted
    )
    sent_to_engine, waiting, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    member_allowed = cog.bot.allowed_by_whitelist_blacklist

    async def repeat_first(character, turns):
        assert turns[0].text == "읽기 제한 정보"
        sent_to_engine.set()
        return Reply(turns[0].text, "neutral")

    async def pause_after_member_check(*args, **kwargs):
        result = await member_allowed(*args, **kwargs)
        if sent_to_engine.is_set():
            waiting.set()
            await release.wait()
        return result

    chat.respond.side_effect = repeat_first
    monkeypatch.setattr(cog.bot, "allowed_by_whitelist_blacklist", pause_after_member_check)
    running = asyncio.create_task(cog.on_message(chat.message(f"{MENTION} 다시 알려줘")))
    try:
        await asyncio.wait_for(waiting.wait(), 3)
        restricted.read_message_history = False
    finally:
        release.set()
        await asyncio.wait_for(running, 3)
    chat.channel.send.assert_awaited_once()
    assert (await cog.config.budget())["used"] == 2


async def test_red_policy_uses_replaced_cached_member_roles(chat):
    cog, guild = chat.cog, chat.guild
    await cog.allow.callback(cog, chat.owner, guild.id)
    changed = MagicMock(spec=discord.Member)
    changed.id, changed.guild, changed.bot = chat.author.id, guild, False
    changed._roles = [OTHER_ID]
    guild.get_member.side_effect = {BOT_ID: guild.me, changed.id: changed}.get
    await cog.bot.add_to_blacklist([OTHER_ID], guild=guild)
    try:
        await cog.on_message(chat.message(f"{MENTION} 바뀐 역할"))
        chat.respond.assert_not_awaited()
        assert (await cog.config.budget())["used"] == 0
    finally:
        await cog.bot.remove_from_blacklist([OTHER_ID], guild=guild)


@pytest.mark.parametrize("change", ["roles", "replace_member"])
async def test_role_blocklist_change_while_policy_waits_stops_gpt(chat, monkeypatch, change):
    cog, guild = chat.cog, chat.guild
    await cog.allow.callback(cog, chat.owner, guild.id)
    await cog.bot.add_to_blacklist([OTHER_ID], guild=guild)
    reserved, entered, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    reserve = cog._reserve_request
    member_allowed = cog.bot.allowed_by_whitelist_blacklist

    async def mark_reservation():
        result = await reserve()
        reserved.set()
        return result

    async def delayed_policy(*args, **kwargs):
        result = await member_allowed(*args, **kwargs)
        if reserved.is_set():
            entered.set()
            await release.wait()
        return result

    monkeypatch.setattr(cog, "_reserve_request", mark_reservation)
    monkeypatch.setattr(cog.bot, "allowed_by_whitelist_blacklist", delayed_policy)
    running = asyncio.create_task(cog.on_message(chat.message(f"{MENTION} 역할 변경 도중")))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        member = chat.author
        if change == "replace_member":
            member = MagicMock(spec=discord.Member)
            member.id, member.guild, member.bot = chat.author.id, guild, False
            guild.get_member.side_effect = {BOT_ID: guild.me, member.id: member}.get
        member._roles = [OTHER_ID]
    finally:
        release.set()
        await asyncio.wait_for(running, 3)
        await cog.bot.remove_from_blacklist([OTHER_ID], guild=guild)
    chat.respond.assert_not_awaited()
    chat.channel.send.assert_not_awaited()


@pytest.mark.parametrize("lose_access", ["reader", "bot"])
async def test_posted_history_reply_is_removed_if_read_access_was_revoked_during_send(
    chat, lose_access
):
    cog = chat.cog
    await cog.allow.callback(cog, chat.owner, chat.guild.id)
    await cog.on_message(chat.message(f"{MENTION} 처음 질문"))
    sent, release = asyncio.Event(), asyncio.Event()
    posted = MagicMock(spec=discord.Message)
    posted.delete = AsyncMock()

    async def delayed_post(*args, **kwargs):
        sent.set()
        await release.wait()
        return posted

    chat.channel.send.side_effect = delayed_post
    restricted, permitted = discord.Permissions.all(), discord.Permissions.all()
    target = chat.author if lose_access == "reader" else chat.guild.me
    chat.channel.permissions_for.side_effect = (
        lambda member: restricted if member is target else permitted
    )
    running = asyncio.create_task(cog.on_message(chat.message(f"{MENTION} 삭제될 답변의 질문")))
    try:
        await asyncio.wait_for(sent.wait(), 3)
        restricted.read_message_history = False
    finally:
        release.set()
        await asyncio.wait_for(running, 3)
    assert chat.respond.await_args.args[1][0].text == "처음 질문"
    posted.delete.assert_awaited_once_with()
    restricted.read_message_history = True
    chat.channel.send.side_effect = None
    await cog.on_message(chat.message(f"{MENTION} 복구 후 질문"))
    assert [turn.text for turn in chat.respond.await_args.args[1]] == [
        "처음 질문",
        REPLY.text,
        "복구 후 질문",
    ]
