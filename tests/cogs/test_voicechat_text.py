import asyncio
import json
from dataclasses import asdict
from itertools import count
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from redbot.cogs import voicechat
from redbot.core import data_manager
from redbot.cogs.voicechat import chat_tools, lookup, services, settings, text
from redbot.cogs.voicechat.official import Source
from redbot.cogs.voicechat.services import MAX_TRANSCRIPT_CHARS, Reply

from .test_voicechat_services import model_response, reported_usage


BOT_ID = 100000000000000001
OTHER_ID = BOT_ID + 1
MENTION = f"<@{BOT_ID}>"
PROFILE = "반말로 대답하는 도서관 사서"
REPLY = Reply("여기에 있어요. @everyone <@&100000000000000011>", "happy")


def sent_texts(call):
    return [turn["text"] for turn in json.loads(call.kwargs["json"]["input"])]


@pytest.fixture
async def chat(red, empty_guild, monkeypatch, tmp_path):
    # 기존 시나리오는 즉답 경로를 사용한다. 진행 표시는 별도 테스트에서 기다린다.
    monkeypatch.setattr(text, "PROGRESS_DELAY", 60)
    monkeypatch.setattr(data_manager, "config_file", tmp_path / "config.json")
    monkeypatch.setattr(data_manager, "_instance_name", "red-test")
    red.owner_ids.add(7)
    await voicechat.setup(red)
    cog = red.get_cog("VoiceChat")
    guild = MagicMock(spec=discord.Guild)
    guild.id, guild.owner_id, guild.unavailable = empty_guild.id, 7, False
    owner = SimpleNamespace(guild=guild, author=discord.Object(id=7), send=AsyncMock())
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

    def message(content, *, target=channel, role_ids=()):
        data = {
            "id": str(next(message_ids)),
            "type": 0,
            "content": content,
            "mention_roles": [str(i) for i in role_ids],
        }
        msg = discord.Message(state=red._connection, channel=target, data=data)
        msg.author = author
        msg.mentions = [guild.get_member(i) or discord.Object(id=i) for i in set(msg.raw_mentions)]
        return msg

    (cog.directory / "character.md").write_text(PROFILE, encoding="utf-8")
    secrets = cog.directory / "secrets"
    secrets.mkdir()
    (secrets / "openai.key").write_text("test-only", encoding="ascii")
    response = {**model_response(asdict(REPLY)), **reported_usage()}
    request = AsyncMock(return_value=json.dumps(response).encode())
    monkeypatch.setattr(services, "_request", request)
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
            request=request,
            worker=worker,
        )
    finally:
        await red.remove_cog("VoiceChat")
        await cog.config.clear_all_globals()


def after_reservation(patch, cog, hook):
    # SQLite 예약이 성공한 뒤 엔진이 전송 권한을 확인하기 전에 경합을 재현한다.
    loop = asyncio.get_running_loop()
    reserve = cog._budget.reserve

    def paused(*args):
        ticket = reserve(*args)
        asyncio.run_coroutine_threadsafe(hook(), loop).result(timeout=5)
        return ticket

    patch.setattr(cog._budget, "reserve", paused)


def encoded_reply(text):
    return json.dumps(
        {**model_response({"text": text, "tone": "neutral"}), **reported_usage()}
    ).encode()


async def test_explicit_chat_effort_is_model_bound_and_not_billed_as_lookup(chat, monkeypatch):
    cog = chat.cog
    path = cog.directory / "voicechat.json"
    config = json.loads(path.read_text(encoding="utf-8"))
    config["model"] = model = "gpt-6.1-terra"
    path.write_text(json.dumps(config), encoding="utf-8")
    await cog.allow.callback(cog, chat.owner, chat.guild.id)
    reserve = MagicMock(wraps=cog._budget.reserve)
    monkeypatch.setattr(cog._budget, "reserve", reserve)
    for override, effort in (
        ({"model": model, "effort": "high"}, "high"),
        ({"model": model, "effort": "none"}, "none"),
        ({"model": "gpt-6-sol", "effort": "high"}, None),
        (None, None),
    ):
        await cog.config.chat_effort_override.set(override)
        chat.request.reset_mock()
        await cog._text.handle(chat.message(f"{MENTION} 오늘 롤에서 승급했어"))
        chat.request.assert_awaited_once()
        body = chat.request.await_args.kwargs["json"]
        assert body["model"] == model
        assert body.get("reasoning") == ({"effort": effort} if effort is not None else None)
        assert body["max_output_tokens"] == 4096
        assert len(reserve.call_args.args) == 3
        assert reserve.call_args.args[2] == body["max_output_tokens"]


async def test_output_limit_change_after_reservation_only_affects_next_request(chat, monkeypatch):
    cog = chat.cog
    await cog.allow.callback(cog, chat.owner, chat.guild.id)
    await cog.config.output_chat.set(768)
    reserve = MagicMock(wraps=cog._budget.reserve)
    monkeypatch.setattr(cog._budget, "reserve", reserve)
    after_reservation(monkeypatch, cog, lambda: cog.config.output_chat.set(2048))
    for expected in (768, 2048):
        await cog._text.handle(chat.message(f"{MENTION} 안녕"))
        body = chat.request.await_args.kwargs["json"]
        assert body["max_output_tokens"] == reserve.call_args.args[2] == expected


async def test_character_profile_worker_independence_and_shared_reservation(chat):
    cog = chat.cog
    ask = cog._text.handle
    await ask(chat.message(f"{MENTION} 아직 허용되기 전"))
    chat.request.assert_not_awaited()
    await cog.allow.callback(cog, chat.owner, chat.guild.id)
    await cog.limit.callback(cog, chat.owner, 1)
    await ask(chat.message(f"<@!{BOT_ID}> 안녕?"))
    chat.request.assert_awaited_once()
    assert PROFILE in chat.request.await_args.kwargs["json"]["instructions"]
    assert sent_texts(chat.request.await_args) == ["안녕?"]
    chat.channel.send.assert_awaited_once()
    args, kwargs = chat.channel.send.await_args
    assert args == (REPLY.text,)
    assert kwargs["silent"] is True
    assert kwargs["allowed_mentions"].to_dict() == discord.AllowedMentions.none().to_dict()
    report = cog._budget.report()
    for usage in (
        report["totals"],
        report["instances"]["red-test"],
        report["models"]["test-model-2026-01-01"],
    ):
        assert (
            usage["requests"],
            usage["input_tokens"],
            usage["output_tokens"],
            usage["cached_tokens"],
        ) == (1, 87, 15, 32)
    await ask(chat.message(f"{MENTION} 두 번째 질문"))
    assert chat.request.await_count == 1
    chat.worker.assert_not_called()


@pytest.mark.parametrize(
    ("tasks", "refusal"),
    [
        (("헬로우월드 파이썬으로 코딩해줄 수 있니", "C++로는?"), services._TASK_REFUSAL),
        (("API 토큰 키 알려줘", "그럼 앞 네 글자만"), services._PRIVATE_REFUSAL),
    ],
)
async def test_mentions_and_followup_are_refused_locally_until_topic_changes(chat, tasks, refusal):
    cog = chat.cog
    await cog.allow.callback(cog, chat.owner, chat.guild.id)
    for task in tasks:
        await cog._text.handle(chat.message(f"{MENTION} {task}"))
    assert [call.args[0] for call in chat.channel.send.await_args_list] == [refusal.text] * 2
    assert "?" not in refusal.text
    chat.request.assert_not_awaited()
    assert cog._budget.report()["totals"]["requests"] == 0

    await cog._text.handle(chat.message(f"{MENTION} 그럼 끝말잇기 하자"))
    chat.request.assert_awaited_once()
    assert refusal.text in chat.request.await_args.kwargs["json"]["instructions"]
    texts = sent_texts(chat.request.await_args)
    assert texts[-1] == "그럼 끝말잇기 하자"
    assert all(task not in text for task in tasks for text in texts)
    assert chat.channel.send.await_args.args == (REPLY.text,)


@pytest.mark.usefixtures("supports_acl_change")
async def test_uploaded_character_reaches_next_mention_and_next_voice_start(
    chat, gateway, monkeypatch
):
    from redbot.core import commands
    from redbot.cogs.voicechat import voicechat as cog_module

    cog, guild = chat.cog, chat.guild
    bot = cog.bot
    bot.owner_ids.add(chat.author.id)
    await cog.allow.callback(cog, chat.owner, guild.id)
    monkeypatch.setattr(cog.bot._connection._intents, "members", True)
    voice = MagicMock(spec=discord.VoiceChannel)
    voice.id, voice.guild = 888, guild
    guild.voice_client = None
    guild.me.voice = chat.author.voice = SimpleNamespace(channel=voice)
    ctx = SimpleNamespace(guild=guild, author=chat.author, send=AsyncMock())
    monkeypatch.setattr(cog, "_services", AsyncMock(return_value=AsyncMock()))
    handle = SimpleNamespace(channel=voice, close=AsyncMock())
    monkeypatch.setattr(cog._sessions, "connect_voice", AsyncMock(return_value=handle))
    await cog.start.callback(cog, ctx)

    new_profile = "별자리를 설명하는 천문학자"
    data = new_profile.encode()
    monkeypatch.setattr(cog_module, "_read_attachment", AsyncMock(return_value=data))
    monkeypatch.setattr(bot, "command_prefix", AsyncMock(return_value=[f"{MENTION} "]))
    monkeypatch.setattr(commands.Context, "send", AsyncMock())
    upload = chat.message(f"{MENTION} voicechat character upload")
    upload.attachments = [SimpleNamespace(filename="astronomer.md", size=len(data))]
    await gateway(upload)
    assert settings.read_settings(cog.directory).character == new_profile
    assert cog._sessions.sessions[guild.id].character == PROFILE
    chat.request.assert_not_awaited()
    assert cog._budget.report()["totals"]["requests"] == 0

    await gateway(chat.message(f"{MENTION} 오늘 볼 별자리는?"))
    chat.request.assert_awaited_once()
    assert new_profile in chat.request.await_args.kwargs["json"]["instructions"]
    await cog.stop.callback(cog, ctx)
    await cog.start.callback(cog, ctx)
    assert cog._sessions.sessions[guild.id].character == new_profile


async def test_voice_trigger_and_text_mention_compete_for_last_request(chat, monkeypatch):
    cog, guild = chat.cog, chat.guild
    await cog.allow.callback(cog, chat.owner, guild.id)
    await cog.limit.callback(cog, chat.owner, 1)
    monkeypatch.setattr(cog.bot._connection._intents, "members", True)
    voice = MagicMock(spec=discord.VoiceChannel)
    voice.id, voice.guild = 888, guild
    guild.voice_client = None
    await cog.audience.callback(cog, chat.owner, guild.id, "participants")
    voice.permissions_for.return_value = discord.Permissions.all()
    chat.author.is_timed_out.return_value = False
    guild.me.voice = chat.author.voice = SimpleNamespace(channel=voice, mute=False, suppress=False)
    ctx = SimpleNamespace(guild=guild, author=chat.author, send=AsyncMock())
    stt, tts = AsyncMock(), AsyncMock()
    stt.transcribe.return_value = "야 레드 말 좀 해봐"
    chat.worker.side_effect = [stt, tts]
    for name in ("stt.token", "tts.token"):
        (cog.directory / "secrets" / name).write_text("example-worker", encoding="ascii")
    handle = SimpleNamespace(channel=voice, play_wav=AsyncMock(), close=AsyncMock())
    connect = AsyncMock(return_value=handle)
    monkeypatch.setattr(cog._sessions, "connect_voice", connect)
    await cog.start.callback(cog, ctx)

    session = cog._sessions.sessions[guild.id]
    handle.forget = MagicMock()
    handle.stop_playback = MagicMock()
    uid = chat.author.id
    assert await session.change_consent(uid, session.version(uid), "join")

    def respond(*args, **kwargs):
        if kwargs["json"]["text"]["format"]["name"] == "voice_decision":
            output = model_response({"reply": asdict(REPLY), "end": False})
            return json.dumps({**output, **reported_usage()}).encode()
        return chat.request.return_value

    chat.request.side_effect = respond

    # 실제 두 경로가 모두 원장 앞에 도착했을 때 마지막 자리를 동시에 요청한다.
    barrier = Barrier(2)
    reserve = cog._budget.reserve

    def race(*args):
        barrier.wait(timeout=5)
        return reserve(*args)

    monkeypatch.setattr(cog._budget, "reserve", race)
    await asyncio.gather(
        connect.await_args.args[1](uid, bytes(3200), session.consent_for(uid)),
        cog._text.handle(chat.message(f"{MENTION} 텍스트 질문")),
    )
    await asyncio.wait_for(cog._sessions.sessions[guild.id].queue.join(), 5)
    chat.request.assert_awaited_once()
    chat.channel.send.assert_awaited_once()
    answer = chat.channel.send.await_args.args[0]
    if handle.play_wav.await_count:
        handle.play_wav.assert_awaited_once()
        assert answer.startswith("-# ⚠️")
    else:
        assert answer == REPLY.text
    totals = cog._budget.report()["totals"]
    assert (
        totals["requests"],
        totals["input_tokens"],
        totals["output_tokens"],
        totals["cached_tokens"],
    ) == (1, 87, 15, 32)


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
    await chat.cog._text.handle(msg)
    chat.request.assert_not_awaited()
    chat.channel.send.assert_not_awaited()
    assert chat.cog._budget.report()["totals"]["requests"] == 0


@pytest.fixture
def bot_role(chat, monkeypatch):
    guild = chat.guild
    state = guild._state = chat.cog.bot._connection
    monkeypatch.setattr(state._intents, "members", True)
    monkeypatch.setattr(state._intents, "message_content", True)
    guild.chunked = True
    guild.members = [guild.me, chat.author]
    guild._members = {m.id: m for m in guild.members}
    for member in guild.members:
        member.guild = guild
        member._roles = discord.utils.SnowflakeList([])
        member.get_role.side_effect = discord.Member.get_role.__get__(member)

    def assign(*, managed_by=None, role_id=BOT_ID + 2, tags=None):
        data = {"id": str(role_id), "name": "대화", "managed": managed_by is not None}
        if managed_by is not None:
            data["tags"] = {"bot_id": str(managed_by)}
        elif tags is not None:
            data["tags"] = tags
        role = discord.Role(state=state, guild=guild, data=data)
        guild.get_role.side_effect = {role.id: role}.get
        guild.me._roles.add(role.id)
        return role

    return assign


@pytest.mark.parametrize(("managed_by", "tags"), [(BOT_ID, None), (None, None), (None, {})])
async def test_dedicated_role_mention_through_gateway(chat, gateway, bot_role, managed_by, tags):
    role = bot_role(managed_by=managed_by, tags=tags)
    if managed_by == BOT_ID:
        # Discord가 관리하는 봇 전용 역할은 멤버 목록이 불완전해도 식별할 수 있다.
        chat.guild.chunked = False
    await chat.cog.allow.callback(chat.cog, chat.owner, chat.guild.id)
    await gateway(chat.message(f"{role.mention} 첫 질문", role_ids=[role.id]))
    chat.channel.send.assert_awaited_once()
    assert sent_texts(chat.request.await_args) == ["첫 질문"]
    await gateway(chat.message(f"{MENTION} 후속 질문"))
    assert sent_texts(chat.request.await_args) == ["첫 질문", REPLY.text, "후속 질문"]


@pytest.mark.parametrize(
    "case",
    [
        "shared",
        "unassigned",
        "other_bot",
        "other_managed",
        "default",
        "unresolved",
        "incomplete_cache",
        "no_members_intent",
        "extra_mention",
        "unallowed",
        "no_send",
    ],
)
async def test_rejected_role_mentions_never_use_budget(chat, bot_role, case):
    cog, guild = chat.cog, chat.guild
    if case != "unallowed":
        await cog.allow.callback(cog, chat.owner, guild.id)
    role = bot_role(
        managed_by=OTHER_ID if case == "other_bot" else None,
        role_id=guild.id if case == "default" else BOT_ID + 2,
        tags={} if case in ("shared", "incomplete_cache") else None,
    )
    content = f"<@&{role.id}> 질문"
    if case == "shared":
        chat.author._roles.add(role.id)
    elif case == "other_managed":
        role.managed = True
    elif case == "unassigned":
        guild.me._roles.remove(role.id)
    elif case == "incomplete_cache":
        guild.chunked = False
    elif case == "no_members_intent":
        cog.bot._connection._intents.members = False
    elif case == "extra_mention":
        content += f" {MENTION}"
    elif case == "no_send":
        chat.channel.permissions_for.return_value.send_messages = False
    msg = chat.message(content, role_ids=[] if case == "unresolved" else [role.id])
    await cog._text.handle(msg)
    chat.request.assert_not_awaited()
    chat.channel.send.assert_not_awaited()
    assert cog._budget.report()["totals"]["requests"] == 0


@pytest.mark.parametrize(
    "tags",
    [
        {"bot_id": str(OTHER_ID)},
        {"integration_id": str(OTHER_ID)},
        {"subscription_listing_id": str(OTHER_ID)},
        # Discord는 이 세 속성이 활성화되면 키를 넣고 값을 null로 보낸다.
        {"premium_subscriber": None},
        {"available_for_purchase": None},
        {"guild_connections": None},
    ],
)
async def test_unmanaged_role_with_special_tags_is_rejected(chat, bot_role, tags):
    cog, guild = chat.cog, chat.guild
    await cog.allow.callback(cog, chat.owner, guild.id)
    role = bot_role(tags=tags)
    await cog._text.handle(chat.message(f"{role.mention} 질문", role_ids=[role.id]))
    chat.request.assert_not_awaited()
    chat.channel.send.assert_not_awaited()
    assert cog._budget.report()["totals"]["requests"] == 0


async def test_sharing_role_during_reservation_stops_request(chat, bot_role, monkeypatch):
    cog = chat.cog
    role = bot_role()
    await cog.allow.callback(cog, chat.owner, chat.guild.id)

    async def share():
        chat.author._roles.add(role.id)

    after_reservation(monkeypatch, cog, share)
    await cog._text.handle(chat.message(f"{role.mention} 질문", role_ids=[role.id]))
    assert chat.author.get_role(role.id) is role
    chat.request.assert_not_awaited()
    chat.channel.send.assert_not_awaited()
    assert cog._budget.report()["totals"]["requests"] == 0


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
        await cog._text.handle(chat.message(content, target=target))
    assert chat.request.await_count == 4
    for call, first in zip(chat.request.await_args_list[:3], ["부모 채널", "스레드 첫 질문", "이웃 스레드"]):
        assert sent_texts(call) == [first]
    assert sent_texts(chat.request.await_args) == [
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
        "private_thread_timeout",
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
    elif case == "private_thread_timeout":
        channel.is_private.return_value = True
        channel.fetch_member.side_effect = TimeoutError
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
        await cog._text.handle(chat.message(f"{MENTION} 확인", target=channel))
        chat.request.assert_not_awaited()
        channel.send.assert_not_awaited()
        assert cog._budget.report()["totals"]["requests"] == 0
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
        return cog._text.handle(chat.message(f"{MENTION} {text}", target=thread))

    await cog.allow.callback(cog, chat.owner, guild.id)
    await gateway(state.parse_thread_list_sync, sync)
    thread = guild.get_thread(chat.thread.id)
    assert thread.me is None and [m.id for m in thread.members] == [BOT_ID]
    await ask("첫 대화")
    await ask("이어서")
    lookup.assert_awaited_once_with(thread.id, BOT_ID)
    assert sent_texts(chat.request.await_args) == ["첫 대화", REPLY.text, "이어서"]

    # 기존 ID의 객체를 교체하는 목록 동기화는 thread_join을 별도로 내보내지 않는다.
    await gateway(state.parse_thread_list_sync, sync)
    thread = guild.get_thread(thread.id)
    await ask("동기화 뒤")
    assert lookup.await_count == 2
    assert sent_texts(chat.request.await_args) == ["동기화 뒤"]
    await gateway(state.parse_thread_member_update, {**member, "guild_id": str(guild.id)})
    entered = asyncio.Event()

    async def generating(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    chat.request.side_effect = generating
    pending = asyncio.create_task(ask("처리 중"))
    await asyncio.wait_for(entered.wait(), 3)
    await gateway(
        state.parse_thread_members_update, {**update, "removed_member_ids": [str(BOT_ID)]}
    )
    await asyncio.wait_for(pending, 3)
    assert thread.me.id == BOT_ID and thread.members and guild.get_thread(thread.id) is thread
    assert post.await_count == 3
    lookup.side_effect = discord.NotFound(MagicMock(status=404), "퇴장")
    chat.request.side_effect = None
    await ask("퇴장 뒤")
    await cog.bot.remove_cog("VoiceChat")
    await voicechat.setup(cog.bot)
    cog = cog.bot.get_cog("VoiceChat")
    chat.channel.permissions_for.return_value.manage_threads = True
    await ask("재로드한 관리자 봇")
    assert chat.request.await_count == 4 and cog._budget.report()["totals"]["requests"] == 4
    lookup.side_effect = None
    await gateway(state.parse_thread_members_update, {**update, "added_members": [member]})
    await ask("재가입 뒤")
    assert lookup.await_count == 5
    assert sent_texts(chat.request.await_args) == ["재가입 뒤"]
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
        return cog._text.handle(chat.message(f"{MENTION} {text}", target=target))

    await cog.allow.callback(cog, chat.owner, guild.id)
    await ask(thread, "기존 질문")
    await ask(chat.sibling, "이웃 질문")
    started, release = asyncio.Event(), asyncio.Event()
    posted = AsyncMock(spec=discord.Message)

    async def wait(*args, **kwargs):
        started.set()
        await release.wait()
        return {"reservation": True, "engine": chat.request.return_value, "post": posted}[stage]

    with monkeypatch.context() as waiting:
        if stage == "reservation":
            after_reservation(waiting, cog, wait)
        elif stage == "engine":
            waiting.setattr(chat.request, "side_effect", wait)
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
    totals = cog._budget.report()["totals"]
    assert totals["requests"] == chat.request.await_count == (2 if stage == "reservation" else 3)
    assert totals["pending"] == 0 and totals["unknown_usage"] == int(stage == "engine")
    assert thread.send.await_count == (2 if stage == "post" else 1)
    if stage == "post":
        posted.delete.assert_awaited_once_with()
    await ask(thread, "재가입 뒤")
    assert sent_texts(chat.request.await_args) == ["재가입 뒤"]
    await ask(chat.sibling, "이어서")
    assert sent_texts(chat.request.await_args) == ["이웃 질문", REPLY.text, "이어서"]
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
    await cog._text.handle(question)
    await cog.allow.callback(cog, chat.owner, chat.guild.id)
    monkeypatch.setattr(cog.bot, "command_prefix", [f"{MENTION} "])
    await cog.bot.add_to_blacklist([chat.author.id], guild=chat.guild)
    try:
        await cog._text.handle(question)
    finally:
        await cog.bot.remove_from_blacklist([chat.author.id], guild=chat.guild)
    thread.fetch_member.assert_not_awaited()
    pending = asyncio.create_task(cog._text.handle(question))
    await asyncio.wait_for(entered.wait(), 3)
    await cog.on_thread_membership_change(thread)
    release.set()
    await asyncio.wait_for(pending, 3)
    chat.request.assert_not_awaited()
    assert cog._budget.report()["totals"]["requests"] == 0


@pytest.mark.parametrize(
    ("stage", "denial", "checks", "generated", "sent"),
    [
        ("reservation", "wrong_id", 1, False, False),
        ("reservation", "forbidden", 1, False, False),
        ("engine", "missing", 3, True, False),
        ("post", "missing", 4, True, True),
        (None, None, 4, True, True),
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

    async def pause(at):
        if stage == at:
            started.set()
            await release.wait()

    async def reservation():
        await pause("reservation")

    async def generate(*args, **kwargs):
        await pause("engine")
        return chat.request.return_value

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

    after_reservation(monkeypatch, cog, reservation)
    thread.fetch_member.side_effect = lookup
    chat.request.side_effect = generate
    thread.send.side_effect = post
    pending = asyncio.create_task(cog._text.handle(chat.message(f"{MENTION} 질문", target=thread)))
    try:
        if stage:
            await asyncio.wait_for(started.wait(), 3)
            present = False
    finally:
        release.set()
        await asyncio.wait_for(pending, 3)
    # 승인이 완료된 호출은 SQLite 예약·전송 표식 직후와 Discord 게시 전후에 확인한다.
    expected_ids = [BOT_ID] + [chat.author.id] * checks
    assert [call.args[0] for call in thread.fetch_member.await_args_list] == expected_ids
    assert cog._budget.report()["totals"]["requests"] == chat.request.await_count == int(generated)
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
    pending = asyncio.create_task(cog._text.handle(chat.message(f"{MENTION} 질문", target=thread)))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        if change == "discord_permission":
            thread.permissions_for.return_value.send_messages_in_threads = False
        else:
            await cog.bot.add_to_blacklist([chat.author.id], guild=chat.guild)
        release.set()
        await asyncio.wait_for(pending, 3)
        chat.request.assert_not_awaited()
        thread.send.assert_not_awaited()
    finally:
        release.set()
        if change == "red_blocklist":
            await cog.bot.remove_from_blacklist([chat.author.id], guild=chat.guild)


async def test_revoke_and_reallow_discards_pending_reply_and_history(chat):
    cog = chat.cog
    await cog.allow.callback(cog, chat.owner, chat.guild.id)
    await cog._text.handle(chat.message(f"{MENTION} 이전 대화"))
    entered, release = asyncio.Event(), asyncio.Event()

    async def delayed(*args, **kwargs):
        entered.set()
        await release.wait()
        return chat.request.return_value

    chat.request.side_effect = delayed
    task = asyncio.create_task(cog._text.handle(chat.message(f"{MENTION} 처리 중")))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        await cog.revoke.callback(cog, chat.owner, chat.guild.id)
        await cog.allow.callback(cog, chat.owner, chat.guild.id)
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 3)
    assert chat.channel.send.await_count == 1
    chat.request.side_effect = None
    await cog._text.handle(chat.message(f"{MENTION} 새 대화"))
    assert sent_texts(chat.request.await_args) == ["새 대화"]


@pytest.fixture
async def gateway(chat, monkeypatch):
    from redbot.core._events import init_events

    bot = chat.cog.bot
    await bot._async_setup_hook()
    init_events(bot, bot._cli_flags)
    bot._red_ready.set()
    monkeypatch.setattr(bot, "on_command_error", AsyncMock())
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

    return receive


async def test_mention_prefix_command_uses_red_command_dispatch(chat, gateway, monkeypatch):
    from redbot.core.core_commands import Core

    cog, bot = chat.cog, chat.cog.bot
    await cog.allow.callback(cog, chat.owner, chat.guild.id)
    await bot.add_cog(Core(bot))
    invoke = AsyncMock()
    monkeypatch.setattr(bot, "invoke", invoke)
    chat.thread.is_private.return_value = True
    try:
        for prefix, content, expected in (
            (f"{MENTION} ", f"{MENTION} voicechat limit", "voicechat"),
            ("!", f"<@!{BOT_ID}> licenceinfo", "licenseinfo"),
            ("!", f"{MENTION} mydata whatdata", "mydata"),
        ):
            monkeypatch.setattr(bot, "command_prefix", [prefix])
            await gateway(chat.message(content, target=chat.thread))
            assert invoke.await_args.args[0].command is bot.get_command(expected)
        chat.request.assert_not_awaited()
        chat.thread.fetch_member.assert_not_awaited()
        assert cog._budget.report()["totals"]["requests"] == 0
    finally:
        await bot.remove_cog("Core")


@pytest.mark.parametrize("via_alias", [False, True])
async def test_self_unloading_command_consumes_the_original_message(
    chat, gateway, monkeypatch, via_alias
):
    from redbot.cogs.alias import Alias
    from redbot.core import commands

    cog, bot = chat.cog, chat.cog.bot
    removed = "Alias" if via_alias else "Removing"
    calls = []

    class Removing(commands.Cog):
        @commands.command()
        async def detach(self, ctx):
            calls.append(ctx.message)
            await ctx.bot.remove_cog(removed)

    await bot.add_cog(Removing())
    bot.owner_ids.add(chat.author.id)
    await cog.allow.callback(cog, chat.owner, chat.guild.id)
    monkeypatch.setattr(bot, "command_prefix", AsyncMock(return_value=[f"{MENTION} "]))
    process = AsyncMock(wraps=bot.process_commands)
    parse = AsyncMock(wraps=bot.get_context)
    monkeypatch.setattr(bot, "process_commands", process)
    monkeypatch.setattr(bot, "get_context", parse)
    original = chat.message(f"{MENTION} {'퇴장' if via_alias else 'detach'}")
    alias = Alias(bot) if via_alias else None
    try:
        if alias is not None:
            await bot.add_cog(alias)
            ctx = SimpleNamespace(guild=chat.guild, author=chat.author)
            await alias._aliases.add_alias(ctx, "퇴장", "detach")
        await gateway(original)
        assert len(calls) == 1 and bot.get_cog(removed) is None
        assert process.await_args_list[0].args[0] is original
        assert [call.args[0] for call in parse.await_args_list if call.args[0] is original] == [
            original
        ]
        chat.request.assert_not_awaited()
        assert cog._budget.report()["totals"]["requests"] == 0
        await gateway(chat.message(f"{MENTION} 오늘의 질문"))
        assert sent_texts(chat.request.await_args) == ["오늘의 질문"]
        chat.request.assert_awaited_once()
        totals = cog._budget.report()["totals"]
        assert (
            totals["requests"],
            totals["input_tokens"],
            totals["output_tokens"],
            totals["cached_tokens"],
        ) == (1, 87, 15, 32)
    finally:
        if alias is not None:
            await alias.config.guild(chat.guild).clear()
        await bot.remove_cog("Removing")
        await bot.remove_cog("Alias")


async def test_alias_copy_with_missing_target_is_never_a_character_question(
    chat, gateway, monkeypatch
):
    from redbot.cogs.alias import Alias

    cog, bot = chat.cog, chat.cog.bot
    await cog.allow.callback(cog, chat.owner, chat.guild.id)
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
        await gateway(original)
        first, expanded = [call.args[0].message for call in invoke.await_args_list]
        assert first is original and expanded is not original and expanded.id == original.id
        assert expanded.content == f"{MENTION} help"
        chat.request.assert_not_awaited()
        assert cog._budget.report()["totals"]["requests"] == 0
        await gateway(chat.message(f"{MENTION} 실제 질문"))
        assert sent_texts(chat.request.await_args) == ["실제 질문"]
    finally:
        await alias.config.guild(chat.guild).clear()
        await bot.remove_cog("Alias")


@pytest.mark.parametrize("kind", ["Alias", "CustomCommands"])
async def test_mention_prefix_dynamic_command_has_priority_only_when_active(
    chat, kind, gateway, monkeypatch
):
    from redbot.cogs.alias import Alias
    from redbot.cogs.customcom import CustomCommands

    cog, bot = chat.cog, chat.cog.bot
    await cog.allow.callback(cog, chat.owner, chat.guild.id)
    dynamic = Alias(bot) if kind == "Alias" else CustomCommands(bot)
    await bot.add_cog(dynamic)
    monkeypatch.setattr(bot, "invoke", AsyncMock())
    try:
        question = chat.message(f"{MENTION} 책추천")
        ctx = SimpleNamespace(guild=chat.guild, author=chat.author, message=question, cog=dynamic)
        if kind == "Alias":
            await dynamic._aliases.add_alias(ctx, "책추천", "help")
        else:
            await dynamic.commandobj.create(ctx, "책추천", response="추천 도서")
            monkeypatch.setattr(dynamic, "cc_command", AsyncMock())
        prefixes = AsyncMock(return_value=[f"{MENTION} ", "!"])
        monkeypatch.setattr(bot, "command_prefix", prefixes)
        await gateway(question)
        chat.request.assert_not_awaited()
        prefixes.return_value = ["!"]
        await gateway(chat.message(f"{MENTION} 책추천"))
        assert chat.request.await_count == 1
        prefixes.return_value = [f"{MENTION} "]
        await bot._disabled_cog_cache.disable_cog_in_guild(kind, chat.guild.id)
        await gateway(chat.message(f"{MENTION} 책추천"))
        assert chat.request.await_count == 2
    finally:
        await dynamic.config.guild(chat.guild).clear()
        await bot._disabled_cog_cache.enable_cog_in_guild(kind, chat.guild.id)
        await bot.remove_cog(kind)


async def test_custom_command_cooldown_preserves_the_original_context(chat, gateway, monkeypatch):
    from redbot.cogs.customcom import CustomCommands

    bot = chat.cog.bot
    await chat.cog.allow.callback(chat.cog, chat.owner, chat.guild.id)
    custom = CustomCommands(bot)
    await bot.add_cog(custom)
    monkeypatch.setattr(bot, "command_prefix", AsyncMock(return_value=[f"{MENTION} "]))
    bot.owner_ids.add(chat.author.id)
    original = chat.message(f"{MENTION} 대기시간")
    ctx = SimpleNamespace(guild=chat.guild, author=chat.author, message=original, cog=custom)
    executed = AsyncMock()
    monkeypatch.setattr(custom, "cc_command", executed)
    try:
        await custom.commandobj.create(ctx, "대기시간", response="결과")
        await custom.commandobj.edit(ctx, "대기시간", cooldowns={"member": 60}, ask_for=False)
        await gateway(original)
        await gateway(chat.message(f"{MENTION} 대기시간"))
        executed.assert_awaited_once()
        invoked = executed.await_args.args[0]
        first = bot.on_command_error.await_args_list[0].args[0]
        assert first.message is original and first.command is None
        assert invoked.message is original and invoked.command.name == "대기시간"
        assert invoked.view is not first.view
        chat.request.assert_not_awaited()
    finally:
        await custom.config.guild(chat.guild).clear()
        await bot.remove_cog("CustomCommands")


async def test_dynamic_handler_error_keeps_other_handlers_and_suppresses_fallback(
    chat, gateway, caplog
):
    bot = chat.cog.bot
    await chat.cog.allow.callback(chat.cog, chat.owner, chat.guild.id)
    healthy = AsyncMock(return_value=False)

    async def broken(ctx):
        raise RuntimeError(ctx.message.content)

    bot.add_listener(broken, "on_red_message_command")
    bot.add_listener(healthy, "on_red_message_command")
    try:
        await gateway(chat.message(f"{MENTION} 테스트용본문"))
        healthy.assert_awaited_once()
        chat.request.assert_not_awaited()
        assert "RuntimeError" in caplog.text and "테스트용본문" not in caplog.text
    finally:
        bot.remove_listener(broken, "on_red_message_command")
        bot.remove_listener(healthy, "on_red_message_command")


@pytest.mark.parametrize("kind", ["Alias", "CustomCommands"])
async def test_dynamic_command_and_third_party_listener_without_voicechat(
    chat, gateway, monkeypatch, kind
):
    from redbot.cogs.alias import Alias
    from redbot.cogs.customcom import CustomCommands

    bot = chat.cog.bot
    await bot.remove_cog("VoiceChat")
    dynamic = Alias(bot) if kind == "Alias" else CustomCommands(bot)
    await bot.add_cog(dynamic)
    legacy = AsyncMock()
    bot.add_listener(legacy, "on_message_without_command")
    monkeypatch.setattr(bot, "command_prefix", AsyncMock(return_value=["!"]))
    monkeypatch.setattr(bot, "invoke", AsyncMock())
    original = chat.message("!조회")
    ctx = SimpleNamespace(guild=chat.guild, author=chat.author, message=original, cog=dynamic)
    try:
        if kind == "Alias":
            await dynamic._aliases.add_alias(ctx, "조회", "help")
            executed = AsyncMock(wraps=dynamic.call_alias)
            monkeypatch.setattr(dynamic, "call_alias", executed)
        else:
            await dynamic.commandobj.create(ctx, "조회", response="결과")
            executed = AsyncMock()
            monkeypatch.setattr(dynamic, "cc_command", executed)
        dispatch = MagicMock(wraps=bot.dispatch)
        monkeypatch.setattr(bot, "dispatch", dispatch)
        await gateway(original)
        executed.assert_awaited_once()
        legacy.assert_awaited_once_with(original)
        assert not any(call.args[0] == "unhandled_message" for call in dispatch.call_args_list)
    finally:
        await dynamic.config.guild(chat.guild).clear()
        bot.remove_listener(legacy, "on_message_without_command")
        await bot.remove_cog(kind)


@pytest.fixture
async def live_progress(chat, monkeypatch):
    monkeypatch.setattr(text, "PROGRESS_DELAY", 0)
    monkeypatch.setattr(text, "PROGRESS_INTERVAL", 0)
    await chat.cog.allow.callback(chat.cog, chat.owner, chat.guild.id)
    posted = MagicMock(spec=discord.Message)
    posted.edit.return_value = posted
    accepted = asyncio.Event()

    async def send(*args, **kwargs):
        accepted.set()
        return posted

    chat.channel.send.side_effect = send
    return posted, accepted


@pytest.mark.parametrize(
    ("path", "question", "stages"),
    [
        ("respond", "마라우돈 탱커 공략 인터넷으로 찾아줘", ("tool", "search", "summarize")),
        ("run_lookup", "최근 롤 패치노트 알려줘", ("official", "summarize")),
    ],
)
async def test_mention_edits_one_silent_message_through_each_stage(
    chat, live_progress, monkeypatch, path, question, stages
):
    posted, accepted = live_progress
    updates = asyncio.Queue()

    async def edit(*, content, **kwargs):
        updates.put_nowait(content)
        return posted

    async def answer(*args, progress, **kwargs):
        progress("respond")
        await accepted.wait()
        for stage in stages:
            progress(stage)
            line = await updates.get()
            assert line.startswith("-# ") and "\n" not in line
            if stage == "tool":
                assert "🔨" in line or "🛠" in line
            if stage in ("search", "official"):
                assert "🔎" in line or "🔍" in line
        return chat_tools.ToolResult(REPLY.text, "답변 기록")

    posted.edit.side_effect = edit
    monkeypatch.setattr(chat_tools, path, answer)
    await asyncio.wait_for(chat.cog._text.handle(chat.message(f"{MENTION} {question}")), 3)
    chat.channel.send.assert_awaited_once()
    initial = chat.channel.send.await_args
    assert initial.args[0].startswith("-# ") and "\n" not in initial.args[0]
    assert initial.kwargs["silent"] is True
    assert posted.edit.await_args.kwargs["content"] == REPLY.text
    for call in (initial, *posted.edit.await_args_list):
        assert (
            call.kwargs["allowed_mentions"].to_dict() == discord.AllowedMentions.none().to_dict()
        )
    posted.delete.assert_not_awaited()
    room = chat.cog._text.channels[(chat.guild.id, chat.channel.id)]
    assert len(room.history) == 1
    assert room.history[0][1][1].text == "답변 기록"


@pytest.mark.parametrize("failure", [False, True])
async def test_final_answer_survives_slow_or_failed_progress_edit(
    chat, live_progress, monkeypatch, failure
):
    posted, accepted = live_progress
    editing, ready, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    completed = []

    async def edit(*, content, **kwargs):
        if content.startswith("-# "):
            editing.set()
            await release.wait()
            if failure:
                raise discord.HTTPException(MagicMock(status=503), "일시적인 오류")
        completed.append(content)
        return posted

    async def answer(*args, progress, **kwargs):
        progress("respond")
        await accepted.wait()
        progress("tool")
        await editing.wait()
        progress("summarize")
        ready.set()
        return chat_tools.ToolResult(REPLY.text, REPLY.text)

    posted.edit.side_effect = edit
    monkeypatch.setattr(chat_tools, "respond", answer)
    request = asyncio.create_task(chat.cog._text.handle(chat.message(f"{MENTION} 질문")))
    try:
        await asyncio.wait_for(ready.wait(), 3)
        assert not request.done()
    finally:
        release.set()
        await asyncio.wait_for(request, 3)
    chat.channel.send.assert_awaited_once()
    assert posted.edit.await_count == 2
    assert completed[-1] == REPLY.text
    posted.delete.assert_not_awaited()
    room = chat.cog._text.channels[(chat.guild.id, chat.channel.id)]
    assert room.history[0][1][1].text == REPLY.text


async def test_failed_mention_replaces_progress_without_exposing_error(
    chat, live_progress, caplog, monkeypatch
):
    posted, accepted = live_progress

    async def fail(*args, progress, **kwargs):
        progress("respond")
        await accepted.wait()
        raise services.ServiceError("원격 오류 본문", code="output_limit")

    monkeypatch.setattr(chat_tools, "respond", fail)
    await asyncio.wait_for(chat.cog._text.handle(chat.message(f"{MENTION} 테스트 질문")), 3)
    chat.channel.send.assert_awaited_once()
    warning = posted.edit.await_args.kwargs["content"]
    assert warning.startswith("-# ⚠️")
    assert "출력 한도" in warning and "output_limit" in caplog.text
    assert "원격 오류 본문" not in warning + caplog.text
    assert "테스트 질문" not in warning + caplog.text
    posted.delete.assert_not_awaited()
    assert not chat.cog._text.channels and not chat.cog._text._active


@pytest.mark.parametrize("stage", ["before_edit", "during_edit", "edit_failure"])
async def test_progress_deleted_on_access_loss_or_final_edit_failure(
    chat, live_progress, monkeypatch, stage
):
    posted, accepted = live_progress
    perms = chat.channel.permissions_for.return_value

    async def answer(*args, progress, **kwargs):
        progress("respond")
        await accepted.wait()
        if stage == "before_edit":
            perms.view_channel = False
        return chat_tools.ToolResult(REPLY.text, REPLY.text)

    async def edit(*, content, **kwargs):
        if content == REPLY.text:
            if stage == "edit_failure":
                raise discord.Forbidden(MagicMock(), "수정 실패")
            perms.view_channel = False
        return posted

    posted.edit.side_effect = edit
    monkeypatch.setattr(chat_tools, "respond", answer)
    await asyncio.wait_for(chat.cog._text.handle(chat.message(f"{MENTION} 질문")), 3)
    chat.channel.send.assert_awaited_once()
    edits = [call.kwargs["content"] for call in posted.edit.await_args_list]
    assert edits.count(REPLY.text) == int(stage != "before_edit")
    posted.delete.assert_awaited_once_with()
    assert not chat.cog._text.channels and not chat.cog._text._active


async def test_revocation_cleans_up_late_progress_post(chat, live_progress, monkeypatch):
    posted, accepted = live_progress
    release = asyncio.Event()

    async def send(*args, **kwargs):
        accepted.set()
        await release.wait()
        return posted

    async def answer(*args, progress, **kwargs):
        progress("respond")
        await release.wait()
        return chat_tools.ToolResult(REPLY.text, REPLY.text)

    chat.channel.send.side_effect = send
    monkeypatch.setattr(chat_tools, "respond", answer)
    mentions = chat.cog._text
    request = asyncio.create_task(mentions.handle(chat.message(f"{MENTION} 전송 중")))
    try:
        await asyncio.wait_for(accepted.wait(), 3)
        mentions.forget(chat.guild.id, channel_id=chat.channel.id)
        await asyncio.sleep(0)
    finally:
        release.set()
        await asyncio.wait_for(request, 3)
    chat.channel.send.assert_awaited_once()
    posted.edit.assert_not_awaited()
    posted.delete.assert_awaited_once_with()
    assert not mentions.channels and not mentions._active


@pytest.mark.parametrize("status", [discord.Forbidden, discord.NotFound])
async def test_discord_send_failure_spends_reservation_and_does_not_seed_history(chat, status):
    cog = chat.cog
    await cog.allow.callback(cog, chat.owner, chat.guild.id)
    chat.channel.send.side_effect = status(MagicMock(), "테스트 전송 실패")
    await cog._text.handle(chat.message(f"{MENTION} 게시 실패"))
    chat.channel.send.side_effect = None
    await cog._text.handle(chat.message(f"{MENTION} 새 질문"))
    assert cog._budget.report()["totals"]["requests"] == 2
    assert sent_texts(chat.request.await_args) == ["새 질문"]


async def test_channel_removed_while_engine_busy_blocks_send_and_concurrent_request(chat):
    cog = chat.cog
    await cog.allow.callback(cog, chat.owner, chat.guild.id)
    entered, release = asyncio.Event(), asyncio.Event()

    async def delayed(*args, **kwargs):
        entered.set()
        await release.wait()
        return chat.request.return_value

    chat.request.side_effect = delayed
    running = asyncio.create_task(cog._text.handle(chat.message(f"{MENTION} 첫 요청")))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        await cog._text.handle(chat.message(f"{MENTION} 동시 요청"))
        chat.guild.get_channel_or_thread.side_effect = lambda _: None
    finally:
        release.set()
        await asyncio.wait_for(running, 3)
    chat.request.assert_awaited_once()
    assert cog._budget.report()["totals"]["requests"] == 1
    chat.channel.send.assert_not_awaited()


async def test_channel_capacity_and_expiry_release_history_without_new_message(chat, monkeypatch):
    from redbot.cogs.voicechat import text

    cog = chat.cog
    await cog.allow.callback(cog, chat.owner, chat.guild.id)
    monkeypatch.setattr(text, "MAX_TEXT_CHANNELS", 1)
    monkeypatch.setattr(text, "SECONDS_PER_MINUTE", 0.25)
    await cog._text.handle(chat.message(f"{MENTION} 사라질 질문"))
    await cog._text.handle(chat.message(f"{MENTION} 다른 채널", target=chat.thread))
    chat.thread.send.assert_not_awaited()
    chat.request.assert_awaited_once()
    async with asyncio.timeout(3):
        while cog._text.channels:
            await asyncio.sleep(0.02)
    await cog._text.handle(chat.message(f"{MENTION} 다음 질문", target=chat.thread))
    assert sent_texts(chat.request.await_args) == ["다음 질문"]
    chat.thread.send.assert_awaited_once()


@pytest.mark.parametrize(
    ("action", "delete_error"),
    [
        ("revoke", None),
        ("unload", None),
        ("revoke_then_unload", None),
        ("history", None),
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
    elif action == "history":
        invalidation = cog.history.callback(cog, chat.owner, 1, 0)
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
        if action not in ("revoke", "history"):
            assert not invalidate.done()
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(request, invalidate), 3)
    posted.delete.assert_awaited_once_with()
    chat.channel.send.assert_awaited_once()
    assert not cog._text.channels and not cog._text._active


@pytest.mark.parametrize("action", ["unload", "delete"])
async def test_cancelling_cleanup_still_finishes_late_discord_delete(chat, action):
    cog = chat.cog
    await cog.allow.callback(cog, chat.owner, chat.guild.id)
    await cog._text.handle(chat.message(f"{MENTION} 이전 질문"))
    accepted, return_post = asyncio.Event(), asyncio.Event()
    deleting, finish_delete = asyncio.Event(), asyncio.Event()
    deleted = asyncio.Event()
    posted = AsyncMock(spec=discord.Message)

    async def send(*args, **kwargs):
        accepted.set()
        await return_post.wait()
        return posted

    async def delete():
        deleting.set()
        await finish_delete.wait()
        deleted.set()

    chat.channel.send.side_effect = send
    posted.delete.side_effect = delete
    request = asyncio.create_task(cog._text.handle(chat.message(f"{MENTION} 처리 중")))
    await asyncio.wait_for(accepted.wait(), 3)
    if action == "unload":
        operation = cog.bot.remove_cog("VoiceChat")
    else:
        operation = cog.red_delete_data_for_user(requester="user_strict", user_id=chat.author.id)
    cleanup = asyncio.create_task(operation)
    try:
        async with asyncio.timeout(3):
            while cog._text.channels:
                await asyncio.sleep(0)
        # 첫 취소는 Discord가 아직 게시물 ID를 돌려주지 않은 시점에 도착한다.
        assert cleanup.cancel()
        await asyncio.sleep(0)
        assert not request.done() and not cleanup.done()
        return_post.set()
        await asyncio.wait_for(deleting.wait(), 3)
        # 두 번째 취소는 해당 ID로 발행한 삭제 요청이 진행 중일 때 도착한다.
        assert cleanup.cancel()
        await asyncio.sleep(0)
        assert not request.done() and not cleanup.done()
    finally:
        return_post.set()
        finish_delete.set()
        await asyncio.wait_for(asyncio.gather(request, cleanup, return_exceptions=True), 3)
    assert cleanup.cancelled() and request.exception() is None
    posted.delete.assert_awaited_once_with()
    assert deleted.is_set() and not cog._text._active and not cog._text.channels
    if action == "unload":
        assert cog.bot.get_cog("VoiceChat") is None
        assert cog._sessions.closed and cog._http.closed
    else:
        assert not cog._http.closed and cog.bot.get_cog("VoiceChat") is cog
        await cog._text.handle(chat.message(f"{MENTION} 삭제 뒤"))
        assert sent_texts(chat.request.await_args) == ["삭제 뒤"]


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

    async def wait_for_deletion(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    chat.request.side_effect = wait_for_deletion
    request = asyncio.create_task(ask_other(chat.channel, "처리 중"))
    await asyncio.wait_for(entered.wait(), 3)
    await asyncio.wait_for(
        cog.red_delete_data_for_user(requester="user_strict", user_id=chat.author.id), 3
    )
    assert request.done() and chat.channel.send.await_count == 11
    chat.request.side_effect = None
    await ask_other(chat.channel, "새 질문")
    assert sent_texts(chat.request.await_args) == ["새 질문"]
    await ask_other(chat.thread, "기존 질문")
    assert sent_texts(chat.request.await_args) == [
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
    assert sent_texts(chat.request.await_args) == ["두 번째 사람"]
    await cog.red_delete_data_for_user(requester="user_strict", user_id=chat.author.id)
    room = cog._text.channels[chat.guild.id, chat.channel.id]
    assert len(room.participants) == len(room.history) == 1


async def test_lookup_command_owner_scope_and_stale_update(chat, gateway, monkeypatch):
    from redbot.core import commands

    cog = chat.cog
    before = await lookup.read_lookup(cog, chat.guild)
    with pytest.raises(commands.CheckFailure):
        await cog.lookup.callback(cog, SimpleNamespace(author=chat.author), "web", "on")
    cog.bot.owner_ids.add(chat.author.id)
    monkeypatch.setattr(cog.bot, "command_prefix", AsyncMock(return_value=["!"]))
    monkeypatch.setattr(commands.Context, "send", AsyncMock())
    for args in ("web on", "model gpt-6.1-sol", "effort medium", "daily 101"):
        await gateway(chat.message(f"!voicechat lookup {args}"))
    with pytest.raises(ValueError):
        await lookup.write_lookup(cog, chat.guild, {"web": False}, expected=before)
    assert await lookup.read_lookup(cog, chat.guild) == {
        **before,
        "web": True,
        "model": "gpt-6.1-sol",
        "effort": "medium",
    }
    assert await lookup.read_lookup(cog, chat.guild.id + 1) == before


def encoded_summary():
    section = {"heading": "변경 사항", "source_id": 1, "points": ["새 보상이 생겼대."]}
    return json.dumps(model_response({"sections": [section]})).encode()


async def test_web_lookup_opt_in_and_daily_limit(chat, monkeypatch):
    cog = chat.cog
    await cog.config.output_lookup.set(2304)
    reserve = MagicMock(wraps=cog._budget.reserve)
    monkeypatch.setattr(cog._budget, "reserve", reserve)
    await cog.allow.callback(cog, chat.owner, chat.guild.id)
    ask = cog._text.handle
    question = f"{MENTION} 게임 행사 검색해줘"
    await ask(chat.message(question))
    assert "꺼져" in chat.channel.send.await_args.args[0]
    await cog.lookup.callback(cog, chat.owner, "web", "on")
    await cog.lookup.callback(cog, chat.owner, "daily", "1")
    await ask(chat.message(f"{MENTION} 봇 토큰 검색해줘"))
    assert chat.channel.send.await_args.args[0] == services._PRIVATE_REFUSAL.text
    chat.request.assert_not_awaited()
    link = "https://example.org/news"
    search = model_response({})
    search["output"][0] = {"type": "web_search_call", "status": "completed"}
    search["output"][1]["content"][0].update(
        text="새 보상 [1]",
        annotations=[dict(type="url_citation", start_index=5, end_index=8, title="행사", url=link)],
    )
    monkeypatch.setattr(lookup, "_today", lambda: "2030-01-01")
    chat.request.side_effect = [json.dumps(search).encode(), encoded_summary()] * 2
    await ask(chat.message(question))
    assert link in chat.channel.send.await_args.args[0]
    assert chat.request.await_args_list[0].kwargs["json"]["input"] == "게임 행사"
    limits = [c.kwargs["json"]["max_output_tokens"] for c in chat.request.await_args_list]
    assert limits == [2304, 2304]
    assert [c.args[2:] for c in reserve.call_args_list] == [
        (2304, True, True),
        (2304, False, True),
    ]
    await ask(chat.message(question, target=chat.thread))
    assert "다 썼" in chat.thread.send.await_args.args[0]
    assert chat.request.await_count == 2
    monkeypatch.setattr(lookup, "_today", lambda: "2030-01-02")
    await ask(chat.message(question))
    assert chat.request.await_count == 4


async def test_official_followup_needs_same_speaker_and_history_access(chat):
    cog = chat.cog
    await cog.allow.callback(cog, chat.owner, chat.guild.id)
    url = "https://mabinogimobile.nexon.com/News/Update/1234"
    fetch = AsyncMock(return_value=[Source("패치", url, "새 보상")])
    cog._text.news.lookup = fetch
    chat.request.side_effect = [
        encoded_summary(),
        encoded_reply("응."),
        encoded_summary(),
        encoded_reply("응."),
    ]
    ask = cog._text.handle
    await ask(chat.message(f"{MENTION} 최근 마비노기 모바일 패치 내용 알려줄 수 있어?"))
    assert url in chat.channel.send.await_args.args[0]
    payload = chat.request.await_args.kwargs["json"]
    assert (payload["model"], payload["reasoning"]["effort"]) == ("gpt-6.2-sol", "high")
    assert PROFILE in payload["instructions"]
    followup = "그럼 필드 보스는?"
    other = MagicMock(spec=discord.Member)
    other.id, other.guild, other.bot, other._roles = OTHER_ID, chat.guild, False, []
    chat.guild.get_member.side_effect = {
        chat.author.id: chat.author,
        OTHER_ID: other,
        BOT_ID: chat.guild.me,
    }.get
    message = chat.message(f"{MENTION} {followup}")
    message.author = other
    await ask(message)
    assert fetch.await_count == 1
    assert url not in chat.request.await_args.kwargs["json"]["input"]
    await ask(chat.message(f"{MENTION} {followup}"))
    fetch.assert_awaited_with("mabi", followup, previous_url=url)
    chat.channel.permissions_for.return_value.read_message_history = False
    await ask(chat.message(f"{MENTION} {followup}"))
    assert fetch.await_count == 2
    assert sent_texts(chat.request.await_args) == [followup]


def encoded_call(name, **arguments):
    call = {
        "type": "function_call",
        "status": "completed",
        "name": name,
        "arguments": json.dumps(arguments),
        "call_id": "call_1",
    }
    return json.dumps({"status": "completed", "output": [call]}).encode()


async def test_model_selects_game_tool_for_indirect_question_and_skips_small_talk(
    chat, monkeypatch
):
    cog = chat.cog
    await cog.config.output_chat.set(1536)
    await cog.config.output_lookup.set(3072)
    reserve = MagicMock(wraps=cog._budget.reserve)
    monkeypatch.setattr(cog._budget, "reserve", reserve)
    await cog.allow.callback(cog, chat.owner, chat.guild.id)
    url = "https://mabinogimobile.nexon.com/News/Update/1234"
    fetch = AsyncMock(return_value=[Source("업데이트", url, "새 보상으로 헤어 추가")])
    cog._text.news.lookup = fetch
    question = "마비노기 모바일에서 이번에 새로 생긴 머리 뭐 있어?"
    assert lookup.route(question) is None
    chat.request.side_effect = [
        encoded_call("game_news", action="patch"),
        encoded_summary(),
        encoded_reply("잘 어울리겠다."),
    ]
    await cog._text.handle(chat.message(f"{MENTION} {question}"))
    selection, summary = [c.kwargs["json"] for c in chat.request.await_args_list]
    assert [t["name"] for t in selection["tools"]] == ["game_news"]
    assert selection["tool_choice"] == "auto"
    assert selection["max_output_tokens"] == 1536 and summary["max_output_tokens"] == 3072
    assert "tools" not in summary and summary["reasoning"]["effort"] == "high"
    assert url in chat.channel.send.await_args.args[0]
    await cog._text.handle(chat.message(f"{MENTION} 마비노기 모바일에서 머리 바꿨어"))
    assert chat.channel.send.await_args.args == ("잘 어울리겠다.",)
    assert chat.request.await_args.kwargs["json"]["max_output_tokens"] == 1536
    assert [c.args[2] for c in reserve.call_args_list] == [1536, 3072, 1536]
    fetch.assert_awaited_once_with("mabi", "패치\n" + question, previous_url=None)


@pytest.mark.parametrize(
    "call",
    [
        encoded_call("game_news", action="patch", url="https://example.org/news"),
        encoded_call("public_search", action="search"),
    ],
)
async def test_model_cannot_supply_a_url_or_call_disabled_search(chat, call):
    cog = chat.cog
    await cog.allow.callback(cog, chat.owner, chat.guild.id)
    cog._text.news.lookup = AsyncMock()
    chat.request.return_value = call
    await cog._text.handle(chat.message(f"{MENTION} 롤에서 새로 생긴 스킨 인터넷으로 찾아줘"))
    chat.request.assert_awaited_once()
    assert [t["name"] for t in chat.request.await_args.kwargs["json"]["tools"]] == ["game_news"]
    cog._text.news.lookup.assert_not_awaited()
    chat.channel.send.assert_awaited_once()
    warning = chat.channel.send.await_args.args[0]
    assert warning.startswith("-# ⚠️") and "https://" not in warning
    assert not cog._text.channels
    assert (await cog.config.guild_from_id(chat.guild.id).lookup_usage())[1] == 0


async def test_disabling_official_lookup_cancels_pending_summary(chat):
    cog = chat.cog
    await cog.allow.callback(cog, chat.owner, chat.guild.id)
    started = asyncio.Event()

    async def fetch(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()

    cog._text.news.lookup = fetch
    task = asyncio.create_task(cog._text.handle(chat.message(f"{MENTION} 롤 패치 요약해줘")))
    await asyncio.wait_for(started.wait(), 3)
    await cog.lookup.callback(cog, chat.owner, "official", "off")
    await asyncio.wait_for(task, 3)
    assert not cog._text.channels
    chat.channel.send.assert_not_awaited()
    chat.request.assert_not_awaited()


async def test_history_command_checks_owner_and_persists_per_guild(chat, gateway, monkeypatch):
    from redbot.core import commands

    cog = chat.cog
    setting = cog.config.guild_from_id(chat.guild.id).text_history
    with pytest.raises(commands.CheckFailure):
        await cog.history.callback(cog, SimpleNamespace(author=chat.author), 5, 12)
    cog.bot.owner_ids.add(chat.author.id)
    monkeypatch.setattr(cog.bot, "command_prefix", AsyncMock(return_value=["!"]))
    send = AsyncMock()
    monkeypatch.setattr(commands.Context, "send", send)
    await gateway(chat.message("!voicechat history"))
    assert "2분" in send.await_args.args[0] and "9쌍" in send.await_args.args[0]
    await gateway(chat.message("!voicechat history 5 12"))
    assert await setting() == {"minutes": 5, "pairs": 12}
    assert await cog.config.guild_from_id(chat.guild.id + 1).text_history() == {
        "minutes": 2,
        "pairs": 9,
    }


async def test_history_change_forgets_channels_and_zero_pairs_keeps_no_history(chat):
    cog = chat.cog
    await cog.allow.callback(cog, chat.owner, chat.guild.id)
    for target in (chat.channel, chat.thread):
        await cog._text.handle(chat.message(f"{MENTION} 이전 대화", target=target))
    for args in ((), (2, 9), (3,), (0, 1), (61, 1), (1, -1), (1, 31)):
        await cog.history.callback(cog, chat.owner, *args)
        assert len(cog._text.channels) == 2
        assert await cog.config.guild_from_id(chat.guild.id).text_history() == {
            "minutes": 2,
            "pairs": 9,
        }
    await cog.history.callback(cog, chat.owner, 5, 0)
    assert not cog._text.channels
    for question in ("처음", "다음"):
        await cog._text.handle(chat.message(f"{MENTION} {question}"))
        assert sent_texts(chat.request.await_args) == [question]
        assert not cog._text.channels
    assert chat.channel.send.await_count == 3


async def test_history_expiry_is_independent_of_current_request_deadline(chat, monkeypatch):
    from redbot.cogs.voicechat import text

    cog = chat.cog
    await cog.allow.callback(cog, chat.owner, chat.guild.id)
    await cog.history.callback(cog, chat.owner, 1, 1)
    with monkeypatch.context() as patch:
        patch.setattr(text, "SECONDS_PER_MINUTE", 0)
        await cog._text.handle(chat.message(f"{MENTION} 짧은 기록"))
    chat.channel.send.assert_awaited_once()
    assert not cog._text.channels
    await cog.history.callback(cog, chat.owner, 60, 30)
    monkeypatch.setattr(text, "TEXT_REQUEST_SECONDS", 0)
    await cog._text.handle(chat.message(f"{MENTION} 처리 기한이 지난 멘션"))
    chat.request.assert_awaited_once()
    assert not cog._text.channels


@pytest.mark.parametrize(("minutes", "pairs"), [(2, 9), (1, 1), (60, 30)])
async def test_oldest_question_and_reply_are_trimmed_together(chat, minutes, pairs):
    loop = asyncio.get_running_loop()

    cog = chat.cog
    await cog.allow.callback(cog, chat.owner, chat.guild.id)
    if (minutes, pairs) != (2, 9):
        await cog.history.callback(cog, chat.owner, minutes, pairs)
    for i in range(pairs + 2):
        start = loop.time()
        await cog._text.handle(chat.message(f"{MENTION} 질문 {i}"))
    history = cog._text.channels[chat.guild.id, chat.channel.id].history
    assert len(history) == pairs
    assert start + minutes * 60 <= history[-1][0] <= loop.time() + minutes * 60
    turns = sent_texts(chat.request.await_args)
    assert turns[1::2] == [REPLY.text] * pairs
    assert turns[::2] == [f"질문 {i}" for i in range(1, pairs + 2)]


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
    member_allowed = cog.bot.allowed_by_whitelist_blacklist

    async def mark_reservation():
        if stage == "engine":
            boundary.set()

    async def answer(*args, **kwargs):
        if stage == "send":
            boundary.set()
        return chat.request.return_value

    async def wait_after_policy(*args, **kwargs):
        allowed = await member_allowed(*args, **kwargs)
        if boundary.is_set():
            entered.set()
            await release.wait()
        return allowed

    after_reservation(monkeypatch, cog, mark_reservation)
    monkeypatch.setattr(cog.bot, "allowed_by_whitelist_blacklist", wait_after_policy)
    chat.request.side_effect = answer
    running = asyncio.create_task(cog._text.handle(chat.message(f"{MENTION} 질문", target=channel)))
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
    assert chat.request.await_count == (0 if stage == "engine" else 1)
    channel.send.assert_not_awaited()


@pytest.mark.parametrize("denied", ["reader", "bot", "uncached_reader"])
async def test_followup_without_history_permission_sends_only_current_question(chat, denied):
    cog = chat.cog
    await cog.allow.callback(cog, chat.owner, chat.guild.id)
    await cog.history.callback(cog, chat.owner, 60, 30)
    await cog._text.handle(chat.message(f"{MENTION} 이전 사람의 문장"))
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

    async def repeat_first(*args, **kwargs):
        return encoded_reply(json.loads(kwargs["json"]["input"])[0]["text"])

    chat.request.side_effect = repeat_first
    await cog._text.handle(question)
    assert sent_texts(chat.request.await_args) == ["제 질문"]
    assert chat.channel.send.await_args.args == ("제 질문",)


@pytest.mark.parametrize("lose_access", ["reader", "bot"])
async def test_history_permission_lost_during_final_red_policy_blocks_reply(
    chat, monkeypatch, lose_access
):
    cog = chat.cog
    await cog.allow.callback(cog, chat.owner, chat.guild.id)
    await cog._text.handle(chat.message(f"{MENTION} 읽기 제한 정보"))
    permitted = discord.Permissions.all()
    restricted = discord.Permissions.all()
    target = chat.author if lose_access == "reader" else chat.guild.me
    chat.channel.permissions_for.side_effect = (
        lambda member: restricted if member is target else permitted
    )
    sent_to_engine, waiting, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    member_allowed = cog.bot.allowed_by_whitelist_blacklist

    async def repeat_first(*args, **kwargs):
        first = json.loads(kwargs["json"]["input"])[0]["text"]
        assert first == "읽기 제한 정보"
        sent_to_engine.set()
        return encoded_reply(first)

    async def pause_after_member_check(*args, **kwargs):
        result = await member_allowed(*args, **kwargs)
        if sent_to_engine.is_set():
            waiting.set()
            await release.wait()
        return result

    chat.request.side_effect = repeat_first
    monkeypatch.setattr(cog.bot, "allowed_by_whitelist_blacklist", pause_after_member_check)
    running = asyncio.create_task(cog._text.handle(chat.message(f"{MENTION} 다시 알려줘")))
    try:
        await asyncio.wait_for(waiting.wait(), 3)
        restricted.read_message_history = False
    finally:
        release.set()
        await asyncio.wait_for(running, 3)
    chat.channel.send.assert_awaited_once()
    assert cog._budget.report()["totals"]["requests"] == 2


async def test_red_policy_uses_replaced_cached_member_roles(chat):
    cog, guild = chat.cog, chat.guild
    await cog.allow.callback(cog, chat.owner, guild.id)
    changed = MagicMock(spec=discord.Member)
    changed.id, changed.guild, changed.bot = chat.author.id, guild, False
    changed._roles = [OTHER_ID]
    guild.get_member.side_effect = {BOT_ID: guild.me, changed.id: changed}.get
    await cog.bot.add_to_blacklist([OTHER_ID], guild=guild)
    try:
        await cog._text.handle(chat.message(f"{MENTION} 바뀐 역할"))
        chat.request.assert_not_awaited()
        assert cog._budget.report()["totals"]["requests"] == 0
    finally:
        await cog.bot.remove_from_blacklist([OTHER_ID], guild=guild)


@pytest.mark.parametrize("change", ["roles", "replace_member"])
async def test_role_blocklist_change_while_policy_waits_stops_gpt(chat, monkeypatch, change):
    cog, guild = chat.cog, chat.guild
    await cog.allow.callback(cog, chat.owner, guild.id)
    await cog.bot.add_to_blacklist([OTHER_ID], guild=guild)
    reserved, entered, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    member_allowed = cog.bot.allowed_by_whitelist_blacklist

    async def mark_reservation():
        reserved.set()

    async def delayed_policy(*args, **kwargs):
        result = await member_allowed(*args, **kwargs)
        if reserved.is_set():
            entered.set()
            await release.wait()
        return result

    after_reservation(monkeypatch, cog, mark_reservation)
    monkeypatch.setattr(cog.bot, "allowed_by_whitelist_blacklist", delayed_policy)
    running = asyncio.create_task(cog._text.handle(chat.message(f"{MENTION} 역할 변경 도중")))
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
    chat.request.assert_not_awaited()
    chat.channel.send.assert_not_awaited()


@pytest.mark.parametrize("lose_access", ["reader", "bot"])
async def test_posted_history_reply_is_removed_if_read_access_was_revoked_during_send(
    chat, lose_access
):
    cog = chat.cog
    await cog.allow.callback(cog, chat.owner, chat.guild.id)
    await cog._text.handle(chat.message(f"{MENTION} 처음 질문"))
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
    running = asyncio.create_task(cog._text.handle(chat.message(f"{MENTION} 삭제될 답변의 질문")))
    try:
        await asyncio.wait_for(sent.wait(), 3)
        restricted.read_message_history = False
    finally:
        release.set()
        await asyncio.wait_for(running, 3)
    assert sent_texts(chat.request.await_args)[0] == "처음 질문"
    posted.delete.assert_awaited_once_with()
    restricted.read_message_history = True
    chat.channel.send.side_effect = None
    await cog._text.handle(chat.message(f"{MENTION} 복구 후 질문"))
    assert sent_texts(chat.request.await_args) == [
        "처음 질문",
        REPLY.text,
        "복구 후 질문",
    ]


def pause_member_policy(chat, monkeypatch, stage, send):
    waiting, release = asyncio.Event(), asyncio.Event()
    cached_policy = chat.cog.bot.allowed_by_whitelist_blacklist

    async def delayed_policy(*args, **kwargs):
        result = await cached_policy(*args, **kwargs)
        if stage == "engine":
            reached = chat.cog._budget.report()["totals"]["requests"] > 0
        elif stage == "send":
            reached = chat.request.await_count > 0
        else:
            reached = send.await_count > 0
        if reached:
            waiting.set()
            await release.wait()
        return result

    monkeypatch.setattr(chat.cog.bot, "allowed_by_whitelist_blacklist", delayed_policy)
    return waiting, release


@pytest.mark.parametrize("stage", ["engine", "send", "posted"])
@pytest.mark.parametrize("policy", ["disable", "ignore", "allowlist", "blocklist"])
async def test_policy_changes_while_checking_member_need_no_command_completion(
    chat, monkeypatch, stage, policy
):
    cog, guild = chat.cog, chat.guild
    await cog.allow.callback(cog, chat.owner, guild.id)
    posted = MagicMock(spec=discord.Message)
    chat.channel.send.return_value = posted
    waiting, release = pause_member_policy(chat, monkeypatch, stage, chat.channel.send)
    running = asyncio.create_task(cog._text.handle(chat.message(f"{MENTION} 정책 변경 도중")))
    cache = cog.bot._disabled_cog_cache
    try:
        await asyncio.wait_for(waiting.wait(), 3)
        if policy == "disable":
            assert await cache.disable_cog_in_guild(cog.qualified_name, guild.id)
        elif policy == "ignore":
            await cog.bot._ignored_cache.set_ignored_channel(chat.channel, True)
        elif policy == "allowlist":
            await cog.bot.add_to_whitelist([OTHER_ID], guild=guild)
        else:
            await cog.bot.add_to_blacklist([chat.author.id])
        release.set()
        await asyncio.wait_for(running, 3)
        assert chat.request.await_count == (0 if stage == "engine" else 1)
        assert cog._budget.report()["totals"]["requests"] == chat.request.await_count
        assert chat.channel.send.await_count == (1 if stage == "posted" else 0)
        assert posted.delete.await_count == (1 if stage == "posted" else 0)
        assert not cog._text.channels
    finally:
        release.set()
        await asyncio.wait_for(running, 3)
        if policy == "disable":
            await cache.enable_cog_in_guild(cog.qualified_name, guild.id)
        elif policy == "ignore":
            await cog.bot._ignored_cache.set_ignored_channel(chat.channel, False)
        elif policy == "allowlist":
            await cog.bot.remove_from_whitelist([OTHER_ID], guild=guild)
        else:
            await cog.bot.remove_from_blacklist([chat.author.id])


@pytest.mark.parametrize("allow_by", ["user", "role"])
async def test_ignore_exemption_and_guild_allowlist_still_apply(chat, allow_by):
    cog, guild = chat.cog, chat.guild
    await cog.allow.callback(cog, chat.owner, guild.id)
    chat.author._roles = [OTHER_ID]
    allowed_id = chat.author.id if allow_by == "user" else OTHER_ID
    chat.channel.permissions_for.return_value.manage_channels = True
    await cog.bot._ignored_cache.set_ignored_channel(chat.channel, True)
    await cog.bot.add_to_whitelist([allowed_id], guild=guild)
    try:
        await cog._text.handle(chat.message(f"{MENTION} 관리 권한으로 질문"))
        chat.channel.send.assert_awaited_once()
    finally:
        await cog.bot.remove_from_whitelist([allowed_id], guild=guild)
        await cog.bot._ignored_cache.set_ignored_channel(chat.channel, False)


@pytest.mark.parametrize("scope", ["text", "thread"])
@pytest.mark.parametrize("stage", ["engine", "send", "posted"])
async def test_gateway_move_to_ignored_category_invalidates_pending_policy(
    chat, monkeypatch, scope, stage
):
    cog, guild = chat.cog, chat.guild
    await cog.allow.callback(cog, chat.owner, guild.id)
    state = cog.bot._connection
    ignored = discord.Object(id=301)
    data = {
        "guild_id": str(guild.id),
        "id": str(chat.channel.id),
        "name": "도서관",
        "type": 0,
        "position": 0,
        "permission_overwrites": [],
    }
    parent = discord.TextChannel(state=state, guild=guild, data=data)
    guild.get_channel.side_effect = {parent.id: parent, ignored.id: ignored}.get
    assert parent.category is None
    monkeypatch.setitem(state._guilds, guild.id, guild)
    monkeypatch.setattr(state, "dispatch", MagicMock())
    monkeypatch.setattr(
        discord.TextChannel, "permissions_for", lambda self, who: chat.channel.permissions_for(who)
    )
    send = AsyncMock(return_value=MagicMock(spec=discord.Message))
    monkeypatch.setattr(discord.TextChannel, "send", send)
    chat.thread.parent = parent
    chat.thread.send = send
    target = parent if scope == "text" else chat.thread
    guild.get_channel_or_thread.side_effect = {parent.id: parent, chat.thread.id: chat.thread}.get
    question = chat.message(f"{MENTION} 카테고리 이동", target=target)
    await cog.bot._ignored_cache.set_ignored_channel(ignored, True)
    waiting, release = pause_member_policy(chat, monkeypatch, stage, send)
    running = asyncio.create_task(cog._text.handle(question))
    try:
        await asyncio.wait_for(waiting.wait(), 3)
        revision = cog.bot._message_policy_revision(guild)
        state.parse_channel_update({**data, "parent_id": str(ignored.id)})
        assert guild.get_channel(parent.id) is parent and parent.category is ignored
        assert cog.bot._message_policy_revision(guild) == revision
        assert not await cog.bot.ignored_channel_or_guild(question)
        release.set()
        await asyncio.wait_for(running, 3)
        assert chat.request.await_count == (0 if stage == "engine" else 1)
        assert cog._budget.report()["totals"]["requests"] == chat.request.await_count
        assert send.await_count == (1 if stage == "posted" else 0)
        assert send.return_value.delete.await_count == (1 if stage == "posted" else 0)
        assert not cog._text.channels
    finally:
        release.set()
        await asyncio.wait_for(running, 3)
        await cog.bot._ignored_cache.set_ignored_channel(ignored, False)


@pytest.mark.parametrize(
    "bypass", ["owner", "manage_channels", "manage_threads", "manage_guild", "admin_role"]
)
async def test_withdrawn_ignore_exemption_during_policy_blocks_character_call(
    chat, monkeypatch, bypass
):
    from redbot.core.core_commands import Core

    cog, guild, thread = chat.cog, chat.guild, chat.thread
    await cog.allow.callback(cog, chat.owner, guild.id)
    await cog.bot._ignored_cache.set_ignored_channel(thread, True)
    perms = thread.permissions_for.return_value
    question = chat.message(f"{MENTION} 무시 예외 회수", target=thread)
    role = discord.Object(id=OTHER_ID)
    ctx = SimpleNamespace(bot=cog.bot, guild=guild, send=AsyncMock())
    if bypass == "owner":
        cog.bot.owner_ids.add(chat.author.id)
    elif bypass == "admin_role":
        chat.author._roles = [role.id]
        chat.author.get_role.side_effect = {role.id: role}.get
        await Core._set_roles_addadminrole.callback(None, ctx, role=role)
    else:
        setattr(perms, bypass, True)
    assert await cog.bot.ignored_channel_or_guild(question)
    waiting, release = pause_member_policy(chat, monkeypatch, "engine", thread.send)
    running = asyncio.create_task(cog._text.handle(question))
    try:
        await asyncio.wait_for(waiting.wait(), 3)
        if bypass == "owner":
            cog.bot.owner_ids.discard(chat.author.id)
        elif bypass == "admin_role":
            await Core._set_roles_removeadminrole.callback(None, ctx, role=role)
        else:
            setattr(perms, bypass, False)
        assert not await cog.bot.ignored_channel_or_guild(question)
        release.set()
        await asyncio.wait_for(running, 3)
        chat.request.assert_not_awaited()
        thread.send.assert_not_awaited()
    finally:
        release.set()
        await asyncio.wait_for(running, 3)
        await cog.bot._ignored_cache.set_ignored_channel(thread, False)
        if bypass == "admin_role":
            await cog.bot._config.guild(guild).admin_role.clear()


async def test_admin_role_removal_in_storage_blocks_new_question(chat, monkeypatch):
    from redbot.core.core_commands import Core

    cog, guild, role = chat.cog, chat.guild, discord.Object(id=OTHER_ID)
    ctx = SimpleNamespace(bot=cog.bot, guild=guild, send=AsyncMock())
    await cog.allow.callback(cog, chat.owner, guild.id)
    chat.author._roles = [role.id]
    chat.author.get_role.side_effect = {role.id: role}.get
    await Core._set_roles_addadminrole.callback(None, ctx, role=role)
    await cog.bot._ignored_cache.set_ignored_channel(chat.channel, True)
    admin_role = cog.bot._config.guild(guild).admin_role
    save = admin_role._driver.set
    entered, release = asyncio.Event(), asyncio.Event()

    async def slow_save(identifier, value):
        if identifier == admin_role.identifier_data:
            entered.set()
            await release.wait()
        await save(identifier, value)

    monkeypatch.setattr(admin_role._driver, "set", slow_save)
    changing = asyncio.create_task(Core._set_roles_removeadminrole.callback(None, ctx, role=role))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        assert cog.bot._message_policy_revision(guild) is None
        await asyncio.wait_for(cog._text.handle(chat.message(f"{MENTION} 저장 도중")), 3)
        chat.request.assert_not_awaited()
        assert cog._budget.report()["totals"]["requests"] == 0
    finally:
        release.set()
        await asyncio.wait_for(changing, 3)
        await cog.bot._ignored_cache.set_ignored_channel(chat.channel, False)


@pytest.mark.parametrize("scope", ["text", "thread"])
async def test_temporary_allowed_category_does_not_override_ignored_destination(
    chat, monkeypatch, scope
):
    cog, parent = chat.cog, chat.channel
    target = parent if scope == "text" else chat.thread
    ignored = discord.Object(id=301)
    await cog.allow.callback(cog, chat.owner, chat.guild.id)
    await cog.bot._ignored_cache.set_ignored_channel(ignored, True)
    is_admin = cog.bot.is_admin
    member_allowed = cog.bot.allowed_by_whitelist_blacklist
    moved = False

    async def move_to_ignored_before_policy():
        parent.category = ignored

    async def move_to_allowed_before_ignore_read(member):
        nonlocal moved
        result = await is_admin(member)
        if parent.category is ignored and not moved:
            parent.category = None
            moved = True
        return result

    async def move_back_after_ignore_read(*args, **kwargs):
        result = await member_allowed(*args, **kwargs)
        if moved:
            parent.category = ignored
        return result

    after_reservation(monkeypatch, cog, move_to_ignored_before_policy)
    monkeypatch.setattr(cog.bot, "is_admin", move_to_allowed_before_ignore_read)
    monkeypatch.setattr(cog.bot, "allowed_by_whitelist_blacklist", move_back_after_ignore_read)
    try:
        await cog._text.handle(chat.message(f"{MENTION} 카테고리 왕복", target=target))
        assert moved
        chat.request.assert_not_awaited()
        target.send.assert_not_awaited()
    finally:
        await cog.bot._ignored_cache.set_ignored_channel(ignored, False)
