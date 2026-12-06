import asyncio
import json
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, MagicMock

import discord
import pytest
from discord.ext.commands.view import StringView

from redbot.core import Config, commands, data_manager

from redbot.cogs import voicechat
from redbot.cogs.voicechat import services, settings
from redbot.cogs.voicechat.budget import BudgetError, utc_month
from redbot.cogs.voicechat.voicechat import NOTICE, VoiceChat


@pytest.fixture
async def cog(red, monkeypatch, tmp_path):
    monkeypatch.setattr(data_manager, "config_file", tmp_path / "config.json")
    monkeypatch.setattr(data_manager, "_instance_name", "red-a")
    red.owner_ids.add(7)
    await voicechat.setup(red)
    try:
        yield red.get_cog("VoiceChat")
    finally:
        loaded = red.get_cog("VoiceChat")
        await red.remove_cog("VoiceChat")
        await loaded.config.clear_all_globals()


@pytest.fixture
def vc_ctx(cog, monkeypatch):
    monkeypatch.setattr(cog.bot._connection._intents, "members", True)
    monkeypatch.setattr(cog.bot._connection, "user", SimpleNamespace(id=11, name=None))
    return voice_context(cog, 123, 456)


def voice_context(cog, guild_id, channel_id):
    guild = SimpleNamespace(id=guild_id, voice_client=None, me=SimpleNamespace(id=11, voice=None))
    channel = MagicMock(spec=discord.VoiceChannel)
    channel.id = channel_id
    channel.guild = guild
    channel.send = AsyncMock()
    guild.unavailable = False
    channel.permissions_for.return_value = discord.Permissions.all()
    author = SimpleNamespace(
        id=7,
        bot=False,
        guild=guild,
        _roles=(),
        is_timed_out=lambda: False,
        voice=SimpleNamespace(channel=channel, mute=False, suppress=False),
    )
    guild.get_member = {7: author}.get
    channel.members = [author]
    return SimpleNamespace(
        guild=guild,
        author=author,
        bot=cog.bot,
        cog=cog,
        bot_permissions=discord.Permissions.all(),
        send=AsyncMock(),
    )


async def join(cog, ctx):
    session = cog._sessions.sessions[ctx.guild.id]
    session.handle.forget = MagicMock()
    session.handle.stop_playback = MagicMock()
    uid = ctx.author.id
    assert await session.change_consent(uid, session.version(uid), "join")
    return session.consent_for(uid)


async def test_empty_disconnect_uses_saved_audio_settings_without_loading_audio(cog, vc_ctx):
    assert cog.bot.get_cog("Audio") is None
    guild = vc_ctx.guild
    audio = Config.get_conf(None, 2711759130, cog_name="Audio", force_registration=True)
    settings = audio.guild(guild)
    await settings.clear()
    try:
        assert await cog._empty_disconnect_delay(guild) == 0
        await settings.set_raw("emptydc_enabled", value=True)
        await settings.set_raw("emptydc_timer", value=0)
        assert await cog._empty_disconnect_delay(guild) == 0
        await settings.set_raw("emptydc_timer", value=50)
        assert await cog._empty_disconnect_delay(guild) == 50
        await settings.set_raw("emptydc_enabled", value=False)
        assert await cog._empty_disconnect_delay(guild) == 0
    finally:
        await settings.clear()


async def test_brief_return_without_consent_restarts_empty_channel_timer(cog, vc_ctx, monkeypatch):
    user, guild = vc_ctx.author, vc_ctx.guild
    channel = user.voice.channel
    guild.me.bot = True
    guild.me.voice = SimpleNamespace(channel=channel)
    guild.get_member = {user.id: user, guild.me.id: guild.me}.get
    channel.voice_states = {guild.me.id: guild.me.voice, user.id: user.voice}
    handle = SimpleNamespace(channel=channel, close=AsyncMock())
    monkeypatch.setattr(cog._sessions, "connect_voice", AsyncMock(return_value=handle))
    monkeypatch.setattr(cog._sessions, "empty_disconnect_delay", AsyncMock(return_value=50))
    await cog.allow.callback(cog, vc_ctx, guild.id)
    await cog._sessions.start(channel, ("레드",), "테스트 캐릭터", None)
    session = cog._sessions.sessions[guild.id]
    now = 100
    monkeypatch.setattr(session, "loop", SimpleNamespace(time=lambda: now))
    assert not session.consents
    assert not await session.check_empty_channel()
    assert session.empty_since is None

    absent = SimpleNamespace(channel=None)
    del channel.voice_states[user.id]
    cog._observe_policy("voice_state_update", user, user.voice, absent)
    assert session.empty_since == now
    assert not await session.check_empty_channel()
    now += 49
    # 감시 주기 사이에 잠깐 들어왔다 나가도 이전 대기 시간이 이어지면 안 된다.
    channel.voice_states[user.id] = user.voice
    cog._observe_policy("voice_state_update", user, absent, user.voice)
    assert session.empty_since is None
    del channel.voice_states[user.id]
    cog._observe_policy("voice_state_update", user, user.voice, absent)
    now += 49
    assert not await session.check_empty_channel()
    now += 1
    assert await session.check_empty_channel()


async def test_owner_check_precedes_override_and_callback(cog, vc_ctx, monkeypatch):
    ctx = vc_ctx
    ctx.author.id = 12345
    monkeypatch.setattr(ctx.bot, "verify_permissions_hooks", AsyncMock(return_value=True))
    monkeypatch.setattr(ctx.bot, "cog_disabled_in_guild", AsyncMock(return_value=False))
    for name, arg in (("allow", 123), ("revoke", 123), ("limit", 999)):
        command = cog.bot.get_command("voicechat " + name)
        assert not await command.requires.verify(ctx)
        with pytest.raises(commands.CheckFailure):
            await command.callback(cog, ctx, arg)
    with pytest.raises(commands.CheckFailure):
        await cog.allow.callback(cog, ctx)
    ctx.bot.verify_permissions_hooks.assert_not_awaited()
    assert await cog.config.allowed_guilds() == []
    assert cog._budget.report()["limit"] == 300


@pytest.mark.parametrize(
    ("dm", "argument", "expected"),
    [(False, "", [123]), (False, "789", [789]), (True, "789", [789]), (True, "", [])],
)
async def test_allow_current_or_explicit_guild(cog, vc_ctx, dm, argument, expected):
    if dm:
        vc_ctx.guild = None
    vc_ctx.clean_prefix = "!"
    vc_ctx.message = SimpleNamespace(attachments=[])
    vc_ctx.view = StringView(argument)
    await cog.allow._parse_arguments(vc_ctx)
    await cog.allow.callback(*vc_ctx.args, **vc_ctx.kwargs)
    assert await cog.config.allowed_guilds() == expected
    assert cog._allowed == set(expected)
    vc_ctx.send.assert_awaited_once()
    if dm and not argument:
        assert "!voicechat allow <서버 ID>" in vc_ctx.send.await_args.args[0]


@pytest.mark.parametrize("argument", ["abc", "123 abc"])
async def test_invalid_allow_argument_never_selects_current_guild(cog, vc_ctx, argument):
    vc_ctx.message = SimpleNamespace(attachments=[])
    vc_ctx.view = StringView(argument)
    with pytest.raises(commands.UserInputError):
        await cog.allow._parse_arguments(vc_ctx)
    assert await cog.config.allowed_guilds() == []
    assert not cog._allowed


@pytest.mark.parametrize("key", ["allowed", "audience", "history"])
async def test_settings_preview_rechecked_after_native_command(cog, vc_ctx, key):
    guild_id = vc_ctx.guild.id
    cog.bot._connection._guilds[guild_id] = vc_ctx.guild
    config = cog.config.guild_from_id(guild_id)
    if key == "allowed":
        lock = cog._permissions_lock
        native = cog.allow.callback(cog, vc_ctx, guild_id)
        request = cog._set_allowed(vc_ctx, guild_id, False, expected=False)
    elif key == "audience":
        lock = config.audience.get_lock()
        native = cog.audience.callback(cog, vc_ctx, guild_id, "participants")
        request = cog._set_audience(vc_ctx, guild_id, "owner", expected="owner")
    else:
        lock = config.text_history.get_lock()
        native = cog.history.callback(cog, vc_ctx, 1, 0)
        request = cog._set_history(vc_ctx, guild_id, 3, 5, expected=await config.text_history())
    async with lock:
        first = asyncio.create_task(native)
        second = asyncio.create_task(request)
        await asyncio.sleep(0)
    await first
    with pytest.raises(settings.SettingsError, match="바뀌었"):
        await second
    vc_ctx.send.assert_awaited_once()
    await config.clear()


async def test_server_unavailable_during_audience_disconnect(cog, vc_ctx, monkeypatch):
    guild_id = vc_ctx.guild.id
    cog.bot._connection._guilds[guild_id] = vc_ctx.guild

    async def stop(_):
        vc_ctx.guild.unavailable = True

    monkeypatch.setattr(cog._sessions, "stop", stop)
    with pytest.raises(settings.SettingsError, match="서버"):
        await cog._set_audience(vc_ctx, guild_id, "participants", expected="owner")
    assert await cog.config.guild_from_id(guild_id).audience() == "owner"
    vc_ctx.send.assert_not_awaited()


async def test_empty_allowlist_and_persistent_revoke(cog, vc_ctx, monkeypatch):
    prep = AsyncMock()
    monkeypatch.setattr(cog, "_services", prep)
    await cog.start.callback(cog, vc_ctx)
    prep.assert_not_awaited()
    await cog.allow.callback(cog, vc_ctx, 123)
    await cog.allow.callback(cog, vc_ctx, 123)
    assert await cog.config.allowed_guilds() == [123]
    assert settings.read_settings(cog.directory).names == ("레드",)
    await cog.bot.remove_cog("VoiceChat")
    await voicechat.setup(cog.bot)
    cog = cog.bot.get_cog("VoiceChat")
    assert 123 in cog._allowed
    await cog.revoke.callback(cog, vc_ctx, 123)
    assert settings.read_settings(cog.directory).names == ("레드",)
    await cog.bot.remove_cog("VoiceChat")
    await voicechat.setup(cog.bot)
    loaded = cog.bot.get_cog("VoiceChat")
    assert await loaded.config.allowed_guilds() == []
    await loaded.start.callback(loaded, vc_ctx)
    assert loaded._sessions.active_channel(123) is None


@pytest.mark.parametrize("action", ["stop", "revoke", "disconnect"])
async def test_start_invalidated_while_notice_is_pending(cog, vc_ctx, monkeypatch, action):
    await cog.allow.callback(cog, vc_ctx, 123)
    services = SimpleNamespace(stt=AsyncMock(), tts=AsyncMock(), engine=AsyncMock())
    monkeypatch.setattr(cog, "_services", AsyncMock(return_value=services))
    connect = AsyncMock()
    monkeypatch.setattr(cog._sessions, "start", connect)
    posted = asyncio.Event()
    resume = asyncio.Event()

    async def post(*args, **kwargs):
        posted.set()
        await resume.wait()

    vc_ctx.author.voice.channel.send.side_effect = post
    start = asyncio.create_task(cog.start.callback(cog, vc_ctx))
    await asyncio.wait_for(posted.wait(), 3)
    if action == "revoke":
        await cog.revoke.callback(cog, vc_ctx, 123)
        await cog.allow.callback(cog, vc_ctx, 123)
    elif action == "stop":
        await cog.stop.callback(cog, vc_ctx)
    else:
        await cog.on_disconnect()
    resume.set()
    await start
    connect.assert_not_awaited()


async def test_forbidden_notice_blocks_capture(cog, vc_ctx, monkeypatch):
    await cog.allow.callback(cog, vc_ctx, 123)
    monkeypatch.setattr(cog, "_services", AsyncMock(return_value=AsyncMock()))
    start = AsyncMock()
    monkeypatch.setattr(cog._sessions, "start", start)
    vc_ctx.author.voice.channel.send.side_effect = discord.Forbidden(MagicMock(), "denied")
    await cog.start.callback(cog, vc_ctx)
    start.assert_not_awaited()


@pytest.mark.parametrize("other_cog_took_over", [False, True])
async def test_start_after_failed_join_and_leave(cog, vc_ctx, monkeypatch, other_cog_took_over):
    guild, channel = vc_ctx.guild, vc_ctx.author.voice.channel
    await cog.allow.callback(cog, vc_ctx, guild.id)
    services = SimpleNamespace(stt=AsyncMock(), tts=AsyncMock(), engine=AsyncMock())
    monkeypatch.setattr(cog, "_services", AsyncMock(return_value=services))
    stale = SimpleNamespace(disconnect=AsyncMock(side_effect=[TimeoutError(), None]))
    other = SimpleNamespace(disconnect=AsyncMock())
    handle = SimpleNamespace(channel=channel, close=AsyncMock())
    calls = []

    async def connect(target, callback, **kwargs):
        calls.append(target)
        assert channel.send.await_count == len(calls)
        assert channel.send.await_args.args == (NOTICE,)
        if len(calls) == 1:
            # 입장 중 오류가 발생하고 퇴장 확인도 실패하면 핸들 없이 클라이언트만 남는다.
            guild.voice_client = stale
            await stale.disconnect(force=True)
        if guild.voice_client is not stale:
            raise RuntimeError("Guild voice connection is in use")
        await stale.disconnect(force=True)
        guild.voice_client = handle
        return handle

    monkeypatch.setitem(
        sys.modules, "redbot.cogs.voicechat.transport", SimpleNamespace(connect_voice=connect)
    )
    await cog.start.callback(cog, vc_ctx)
    assert cog._sessions.active_channel(guild.id) is None
    assert guild.voice_client is stale
    await cog.stop.callback(cog, vc_ctx)
    if other_cog_took_over:
        guild.voice_client = other
    await cog.start.callback(cog, vc_ctx)
    assert calls == [channel, channel]
    if other_cog_took_over:
        assert cog._sessions.active_channel(guild.id) is None
        assert guild.voice_client is other
        other.disconnect.assert_not_awaited()
        stale.disconnect.assert_awaited_once_with(force=True)
    else:
        assert cog._sessions.active_channel(guild.id) == channel
        assert guild.voice_client is handle
        assert stale.disconnect.await_count == 2
        await cog.stop.callback(cog, vc_ctx)
        handle.close.assert_awaited_once()


async def test_transport_receives_only_in_announced_channel(cog, vc_ctx, monkeypatch):
    guild, channel = vc_ctx.guild, vc_ctx.author.voice.channel
    await cog.allow.callback(cog, vc_ctx, guild.id)
    services = SimpleNamespace(stt=AsyncMock(), tts=AsyncMock(), engine=AsyncMock())
    monkeypatch.setattr(cog, "_services", AsyncMock(return_value=services))
    handle = SimpleNamespace(channel=channel, close=AsyncMock(), play_wav=AsyncMock())
    callbacks = []

    async def connect(target, callback, **kwargs):
        assert target == channel
        assert channel.send.await_args.args == (NOTICE,)
        assert "OpenAI" in NOTICE and "NAVER Cloud CLOVA Dubbing" in NOTICE
        callbacks.append(callback)
        return handle

    monkeypatch.setitem(
        sys.modules, "redbot.cogs.voicechat.transport", SimpleNamespace(connect_voice=connect)
    )
    await cog.start.callback(cog, vc_ctx)
    assert cog._sessions.active_channel(guild.id) == channel
    await callbacks[0](56, bytes(3200), None)
    services.stt.transcribe.assert_not_awaited()
    before = SimpleNamespace(channel=channel)
    after = SimpleNamespace(channel=object())
    guild.me.guild = guild
    await cog.on_voice_state_update(guild.me, before, after)
    handle.close.assert_awaited_once()
    assert cog._sessions.active_channel(guild.id) is None
    guild.me.voice = before
    await callbacks[0](56, bytes(3200), None)
    services.stt.transcribe.assert_not_awaited()


@pytest.mark.parametrize("timing", ["during_health", "during_join", "after_join"])
@pytest.mark.parametrize("external_change", ["move", "leave"])
async def test_delayed_previous_leave_and_current_voice_change(
    cog, vc_ctx, monkeypatch, timing, external_change
):
    guild, channel = vc_ctx.guild, vc_ctx.author.voice.channel
    other = SimpleNamespace(id=999)
    guild.me.guild = guild
    guild._voice_states = {}
    guild.get_channel = {channel.id: channel, other.id: other}.get
    guild.get_member = lambda _: guild.me

    def update(channel_id):
        data = {"user_id": str(guild.me.id), "session_id": "gateway-session"}
        event = discord.Guild._update_voice_state(guild, data, channel_id)
        guild.me.voice = guild._voice_states.get(guild.me.id)
        return event

    guild.voice_client = object()
    update(channel.id)
    await cog.allow.callback(cog, vc_ctx, guild.id)
    services = SimpleNamespace(stt=AsyncMock(), tts=AsyncMock(), engine=AsyncMock())
    previous_leave = None

    def leave_previous():
        nonlocal previous_leave
        previous_leave = update(None)

    if timing == "during_health":
        services.stt.stt_health.side_effect = leave_previous
    monkeypatch.setattr(cog, "_services", AsyncMock(return_value=services))
    connecting, release = asyncio.Event(), asyncio.Event()
    handle = SimpleNamespace(channel=channel, close=AsyncMock())

    async def connect(target, callback, **kwargs):
        connecting.set()
        await release.wait()
        return handle

    monkeypatch.setattr(cog._sessions, "connect_voice", connect)
    start = asyncio.create_task(cog.start.callback(cog, vc_ctx))
    try:
        await asyncio.wait_for(connecting.wait(), 3)
        if previous_leave is None:
            leave_previous()
        guild.voice_client = object()
        await cog.on_voice_state_update(*update(channel.id))
        if timing == "after_join":
            release.set()
            await asyncio.wait_for(start, 3)

        await cog.on_voice_state_update(*previous_leave)
        assert cog._sessions.active_channel(guild.id) == channel
        handle.close.assert_not_awaited()

        await cog.on_voice_state_update(*update(other.id if external_change == "move" else None))
        assert cog._sessions.active_channel(guild.id) is None
        if timing == "after_join":
            handle.close.assert_awaited_once()
        services.stt.transcribe.assert_not_awaited()
    finally:
        release.set()
        await asyncio.wait_for(start, 3)


async def test_last_request_reserved_once_across_instances_of_cog(cog, vc_ctx):
    await cog.limit.callback(cog, vc_ctx, 1)

    async def reserve():
        try:
            ticket = await asyncio.to_thread(cog._budget.reserve, "model", 10, 5)
            assert await asyncio.to_thread(cog._budget.dispatch, ticket, utc_month())
        except BudgetError:
            return False
        return True

    assert sum(await asyncio.gather(*(reserve() for _ in range(8)))) == 1
    await cog.bot.remove_cog("VoiceChat")
    await voicechat.setup(cog.bot)
    cog = cog.bot.get_cog("VoiceChat")
    assert not await reserve()
    await cog.limit.callback(cog, vc_ctx, 0)
    assert not await reserve()


def test_local_edits_survive_initialization_and_invalid_utf8_fails_closed(tmp_path):
    settings.initialize(tmp_path)
    character = tmp_path / "character.md"
    character.write_text("내 캐릭터", encoding="utf-8")
    config = tmp_path / "voicechat.json"
    data = json.loads(config.read_text(encoding="utf-8"))
    data.update(name="누리", aliases=["누누"])
    config.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8-sig")
    settings.initialize(tmp_path)
    value = settings.read_settings(tmp_path)
    assert value.character == "내 캐릭터"
    assert value.names == ("누리", "누누")
    character.write_bytes(b"\xff")
    with pytest.raises(settings.SettingsError):
        settings.read_settings(tmp_path)


async def test_revocation_persisted_while_transport_is_closing(cog, vc_ctx, monkeypatch):
    await cog.allow.callback(cog, vc_ctx, 123)
    closing = asyncio.Event()
    release = asyncio.Event()

    async def stop(guild_id):
        closing.set()
        await release.wait()

    monkeypatch.setattr(cog._sessions, "stop", stop)
    revoke = asyncio.create_task(cog.revoke.callback(cog, vc_ctx, 123))
    try:
        await asyncio.wait_for(closing.wait(), 3)
        async with asyncio.timeout(3):
            while await cog.config.allowed_guilds():
                await asyncio.sleep(0.01)
        assert 123 not in cog._allowed
    finally:
        release.set()
        await revoke


async def test_core_disable_stops_session(cog, vc_ctx, monkeypatch):
    await cog.allow.callback(cog, vc_ctx, 123)
    channel = vc_ctx.author.voice.channel
    vc_ctx.guild.me.voice = SimpleNamespace(channel=channel)
    assert await cog._can_process(channel)
    stop = AsyncMock()
    monkeypatch.setattr(cog._sessions, "stop", stop)
    monkeypatch.setattr(cog, "_occupied_guilds", lambda: {123})
    cache = cog.bot._disabled_cog_cache
    await cache.disable_cog_in_guild(cog.qualified_name, 123)
    try:
        assert not await cog._can_process(channel)
        vc_ctx.command = SimpleNamespace(qualified_name="command disablecog")
        await cog.on_command_completion(vc_ctx)
        stop.assert_awaited_once_with(123)
    finally:
        await cache.enable_cog_in_guild(cog.qualified_name, 123)


async def test_utterance_to_playback_and_disk_contents(cog, vc_ctx, monkeypatch):
    from redbot.cogs.voicechat.services import Reply

    guild, channel = vc_ctx.guild, vc_ctx.author.voice.channel
    guild.me.voice = SimpleNamespace(channel=channel)
    await cog.allow.callback(cog, vc_ctx, guild.id)
    token_dir = cog.directory / "secrets"
    token_dir.mkdir()
    for name, value in (
        ("stt.token", "local-stt"),
        ("tts.token", "local-tts"),
        ("openai.key", "local-gpt"),
    ):
        (token_dir / name).write_text(value + "\n", encoding="utf-8")
    stt, tts = AsyncMock(), AsyncMock()
    stt.transcribe.return_value = "야 레드 말 좀 해봐"
    reply = Reply("테스트 캐릭터의 대답", "happy")
    response = {
        "model": "gpt-4.1-mini",
        "usage": {
            "input_tokens": 15,
            "output_tokens": 7,
            "input_tokens_details": {"cached_tokens": 2},
        },
        "status": "completed",
        "output": [
            {
                "type": "message",
                "content": [
                    {
                        "type": "output_text",
                        "text": json.dumps(
                            {"reply": {"text": reply.text, "tone": reply.tone}, "end": False}
                        ),
                    }
                ],
            }
        ],
    }
    request = AsyncMock(return_value=json.dumps(response).encode())
    monkeypatch.setattr(services, "_request", request)
    tts.synthesize.return_value = b"fake-wav"
    workers = MagicMock(side_effect=[stt, tts])
    monkeypatch.setattr(settings, "WorkerClient", workers)
    played = asyncio.Event()
    handle = SimpleNamespace(
        channel=channel, play_wav=AsyncMock(side_effect=lambda _: played.set()), close=AsyncMock()
    )
    transport = AsyncMock(return_value=handle)
    monkeypatch.setitem(
        sys.modules, "redbot.cogs.voicechat.transport", SimpleNamespace(connect_voice=transport)
    )

    await cog.start.callback(cog, vc_ctx)
    assert [call.args[1:] for call in workers.call_args_list] == [
        ("http://127.0.0.1:8765", "local-stt"),
        ("http://127.0.0.1:8766", "local-tts"),
    ]
    stt.stt_health.assert_awaited_once()
    tts.health.assert_awaited_once()
    callback = transport.await_args.args[1]
    await callback(7, bytes(3200), await join(cog, vc_ctx))
    await asyncio.wait_for(played.wait(), 3)
    await cog.stop.callback(cog, vc_ctx)
    request.assert_awaited_once()
    assert request.await_args.args[3] == "local-gpt"
    assert stt.transcribe.return_value in request.await_args.kwargs["json"]["input"]
    tts.synthesize.assert_awaited_once_with(reply, can_send=ANY)
    handle.play_wav.assert_awaited_once_with(b"fake-wav")
    totals = cog._budget.report()["totals"]
    assert (
        totals["requests"],
        totals["input_tokens"],
        totals["output_tokens"],
        totals["cached_tokens"],
    ) == (1, 15, 7, 2)
    assert {p.name for p in cog.directory.iterdir()} <= {
        "character.md",
        "secrets",
        "settings.json",
        "voicechat.json",
    }
    for file in (p for p in cog.directory.iterdir() if p.is_file()):
        content = file.read_text(encoding="utf-8")
        if file.suffix == ".json":
            content = json.dumps(json.loads(content), ensure_ascii=False)
        for secret in (stt.transcribe.return_value, reply.text, "local-gpt"):
            assert secret not in content

    for file in cog._budget.directory.glob("usage.sqlite3*"):
        if file.is_file():
            content = file.read_bytes()
            for private in (
                stt.transcribe.return_value,
                reply.text,
                "local-gpt",
                "local-stt",
                "local-tts",
            ):
                assert private.encode("utf-8") not in content


async def test_changed_group_requires_reload_before_using_new_settings(cog):
    current = dict(settings.DEFAULT_SETTINGS, budget_group="another-account")
    changed = settings.read_settings(cog.directory, values=current)
    with pytest.raises(settings.SettingsError, match="다시 로드"):
        await cog._services(changed)


@pytest.mark.parametrize("stop_first", [True, False], ids=["stop-then-unload", "unload"])
async def test_busy_settlement_allows_voice_shutdown_and_budget_recovery(
    cog, vc_ctx, monkeypatch, stop_first
):
    guild, channel = vc_ctx.guild, vc_ctx.author.voice.channel
    guild.me.voice = SimpleNamespace(channel=channel)
    await cog.allow.callback(cog, vc_ctx, guild.id)
    ledger = cog._budget
    ledger.set_limit(1)
    ledger.set_price("gpt-4.1-mini", "1", "0.5", "2")
    ledger.set_dollar_limit("100")
    handle = SimpleNamespace(channel=channel, close=AsyncMock())
    connect = AsyncMock(return_value=handle)
    monkeypatch.setattr(cog._sessions, "connect_voice", connect)
    clients = SimpleNamespace(
        stt=AsyncMock(),
        tts=AsyncMock(),
        engine=services.CharacterEngine(cog._http, "example-key", "gpt-4.1-mini", budget=ledger),
    )
    clients.stt.transcribe.return_value = "야 레드 말 좀 해봐"
    monkeypatch.setattr(cog, "_services", AsyncMock(return_value=clients))
    finish, busy = ledger.finish, asyncio.Event()
    loop = asyncio.get_running_loop()

    def settle(*args):
        try:
            finish(*args)
        except sqlite3.OperationalError as exc:
            assert exc.sqlite_errorcode == sqlite3.SQLITE_BUSY
            loop.call_soon_threadsafe(busy.set)
            raise

    monkeypatch.setattr(ledger, "finish", settle)
    with closing(sqlite3.connect(ledger.path)) as writer:

        async def response(*args, **kwargs):
            writer.execute("BEGIN IMMEDIATE")
            return b'{"service_tier":"default","model":"gpt-4.1-mini","status":"incomplete","usage":{"input_tokens":10,"output_tokens":2}}'

        request = AsyncMock(side_effect=response)
        monkeypatch.setattr(services, "_request", request)
        await cog.start.callback(cog, vc_ctx)
        await connect.await_args.args[1](7, bytes(3200), await join(cog, vc_ctx))
        await asyncio.wait_for(busy.wait(), 3)

        async def shutdown():
            if stop_first:
                await cog.stop.callback(cog, vc_ctx)
            await cog.bot.remove_cog("VoiceChat")

        shutdown_task = asyncio.create_task(shutdown())
        try:
            # 쓰기 잠금을 계속 잡고 있어도 취소한 세션이 정산 재시도를 마쳐야 한다.
            done, _ = await asyncio.wait({shutdown_task}, timeout=3)
        finally:
            writer.rollback()
            await shutdown_task
            await voicechat.setup(cog.bot)

    assert done == {shutdown_task}
    request.assert_awaited_once()
    handle.close.assert_awaited_once()
    clients.tts.synthesize.assert_not_awaited()
    assert cog._http.closed
    reloaded = cog.bot.get_cog("VoiceChat")._budget
    report = reloaded.report()
    assert report["live"] == ["red-a"]
    totals = report["totals"]
    assert (totals["requests"], totals["unknown_usage"], totals["pending"]) == (1, 0, 0)
    assert (totals["input_tokens"], totals["output_tokens"], totals["unknown_cached"]) == (
        10,
        2,
        1,
    )
    assert totals["held_usd"] == "0.000014"
    with pytest.raises(BudgetError):
        reloaded.reserve("gpt-4.1-mini", 10, 2)


async def test_full_instance_refuses_before_health_or_notice(cog, vc_ctx, monkeypatch):
    await cog.allow.callback(cog, vc_ctx, 123)
    prep = AsyncMock()
    monkeypatch.setattr(cog, "_services", prep)
    with monkeypatch.context() as patch:
        patch.setattr(cog._sessions, "sessions", {111: object(), 222: object()})
        await cog.start.callback(cog, vc_ctx)
    prep.assert_not_awaited()
    vc_ctx.author.voice.channel.send.assert_not_awaited()


@pytest.mark.parametrize("command", ["stop", "revoke"])
async def test_close_failure_reports_retry(cog, vc_ctx, monkeypatch, command):
    from redbot.cogs.voicechat.session import SessionError

    await cog.allow.callback(cog, vc_ctx, 123)
    close = AsyncMock(side_effect=[SessionError("cleanup failed"), True])
    monkeypatch.setattr(cog._sessions, "stop", close)
    args = (cog, vc_ctx, 123) if command == "revoke" else (cog, vc_ctx)
    callback = cog.bot.get_command("voicechat " + command).callback
    await callback(*args)
    assert command in vc_ctx.send.await_args.args[0]
    if command == "revoke":
        assert 123 not in cog._allowed
        assert await cog.config.allowed_guilds() == []
    await callback(*args)
    assert close.await_count == 2


async def test_revoke_handles_storage_failure_and_retry(cog, vc_ctx, monkeypatch):
    await cog.allow.callback(cog, vc_ctx, 123)
    driver = cog.config._driver
    with monkeypatch.context() as patch:
        patch.setattr(driver, "set", AsyncMock(side_effect=OSError()))
        await cog.revoke.callback(cog, vc_ctx, 123)
    assert 123 not in cog._allowed
    assert "재시작 전에 revoke" in vc_ctx.send.await_args.args[0]
    await cog.revoke.callback(cog, vc_ctx, 123)
    assert await cog.config.allowed_guilds() == []


async def test_revoke_during_stt_health_prevents_next_request(cog, vc_ctx, monkeypatch):
    await cog.allow.callback(cog, vc_ctx, 123)
    clients = SimpleNamespace(stt=AsyncMock(), tts=AsyncMock())

    async def revoke():
        await cog.revoke.callback(cog, vc_ctx, 123)

    clients.stt.stt_health.side_effect = revoke
    monkeypatch.setattr(cog, "_services", AsyncMock(return_value=clients))
    await cog.start.callback(cog, vc_ctx)
    clients.tts.health.assert_not_awaited()
    vc_ctx.author.voice.channel.send.assert_not_awaited()


def test_legacy_settings_keep_file_bytes_and_require_token_files(tmp_path):
    settings.initialize(tmp_path)
    config = tmp_path / "voicechat.json"
    legacy = {
        k: v for k, v in settings.DEFAULT_SETTINGS.items() if k not in settings.CREDENTIAL_FILES
    }
    before = json.dumps(legacy, ensure_ascii=False).encode("utf-8")
    config.write_bytes(before)
    loaded = settings.read_settings(tmp_path)
    assert loaded.stt_token_file == tmp_path / "secrets/stt.token"
    with pytest.raises(settings.SettingsError, match="stt_token_file"):
        settings.build_clients(loaded)
    assert config.read_bytes() == before


@pytest.mark.parametrize("value", ["", None, 1, [], "abc\x00file"])
def test_invalid_token_path_does_not_reach_clients(tmp_path, value):
    settings.initialize(tmp_path)
    values = dict(settings.DEFAULT_SETTINGS, openai_key_file=value)
    with pytest.raises(settings.SettingsError, match="openai_key_file"):
        settings.read_settings(tmp_path, values=values)


@pytest.mark.parametrize("mutation", ["allow", "revoke"])
async def test_reload_waits_for_durable_permission_change(cog, vc_ctx, monkeypatch, mutation):
    guild_id = vc_ctx.guild.id
    if mutation == "revoke":
        await cog.allow.callback(cog, vc_ctx, guild_id)
    driver = cog.config._driver
    original = driver.set
    saving, release = asyncio.Event(), asyncio.Event()

    async def slow_save(*args, **kwargs):
        saving.set()
        await release.wait()
        await original(*args, **kwargs)

    monkeypatch.setattr(driver, "set", slow_save)
    command = cog.bot.get_command("voicechat " + mutation)
    write = asyncio.create_task(command.callback(cog, vc_ctx, guild_id))
    await asyncio.wait_for(saving.wait(), 3)
    removing = asyncio.create_task(cog.bot.remove_cog("VoiceChat"))
    try:
        async with asyncio.timeout(3):
            while not cog._closing:
                await asyncio.sleep(0)
        assert not cog._is_allowed(guild_id)
        assert not removing.done()
    finally:
        release.set()
        await write
        await removing
        await voicechat.setup(cog.bot)
    loaded = cog.bot.get_cog("VoiceChat")
    assert loaded._is_allowed(guild_id) == (mutation == "allow")
    with pytest.raises(commands.CheckFailure):
        await cog.allow.callback(cog, vc_ctx, 999)
    assert 999 not in await loaded.config.allowed_guilds()


def test_oversized_json_number_is_a_settings_error(tmp_path):
    settings.initialize(tmp_path)
    (tmp_path / "voicechat.json").write_text("1" * 5000, encoding="utf-8")
    with pytest.raises(settings.SettingsError):
        settings.read_settings(tmp_path)


async def test_cancelled_unload_still_releases_live_registration(cog):
    async with cog._permissions_lock:
        cleanup = asyncio.create_task(cog.cog_unload())
        async with asyncio.timeout(3):
            while not cog._closing:
                await asyncio.sleep(0)
        cleanup.cancel()
        await asyncio.sleep(0)
        assert not cleanup.done()
    with pytest.raises(asyncio.CancelledError):
        await cleanup
    assert cog._budget.report()["live"] == []
    assert cog._http.closed


async def test_existing_config_is_imported_once_on_first_load(red, tmp_path, monkeypatch):
    monkeypatch.setattr(data_manager, "config_file", tmp_path / "config.json")
    monkeypatch.setattr(data_manager, "_instance_name", "migrated-red")
    previous = VoiceChat(red)
    await previous.config.budget.set(
        {"month": datetime.now(timezone.utc).strftime("%Y-%m"), "used": 7, "limit": 8}
    )
    for _ in range(2):
        await voicechat.setup(red)
        try:
            budget = red.get_cog("VoiceChat")._budget
            assert budget.report()["totals"]["requests"] == 7
            assert budget.report()["limit"] == 8
        finally:
            await red.remove_cog("VoiceChat")
    await previous.config.clear_all_globals()


async def test_revoking_another_guild_does_not_wait_for_slow_disconnect(cog, vc_ctx, monkeypatch):
    first_closing, release, transcribing = asyncio.Event(), asyncio.Event(), asyncio.Event()
    callbacks = {}
    clients = SimpleNamespace(stt=AsyncMock(), engine=AsyncMock(), tts=AsyncMock())

    async def transcribe(pcm, **kwargs):
        transcribing.set()
        await asyncio.Event().wait()

    async def connect(channel, callback, **kwargs):
        callbacks[channel.guild.id] = callback

        async def close():
            if channel.guild.id == 123:
                first_closing.set()
                await release.wait()

        return SimpleNamespace(channel=channel, close=close, play_wav=AsyncMock())

    clients.stt.transcribe.side_effect = transcribe
    monkeypatch.setattr(cog._sessions, "connect_voice", connect)
    for guild_id in (123, 456):
        await cog.allow.callback(cog, vc_ctx, guild_id)
        guild = SimpleNamespace(id=guild_id)
        channel = SimpleNamespace(id=guild_id + 1, guild=guild)
        guild.me = SimpleNamespace(voice=SimpleNamespace(channel=channel))
        await cog._sessions.start(channel, ("레드",), "테스트 캐릭터", clients)
    session = cog._sessions.sessions[456]
    session.present = lambda *args: True
    session.can_participate = session.can_process = AsyncMock(return_value=True)
    session.handle.forget = MagicMock()
    session.handle.stop_playback = MagicMock()
    assert await session.change_consent(9, session.version(9), "join")
    token = session.consent_for(9)
    await callbacks[456](9, bytes(3200), token)
    await asyncio.wait_for(transcribing.wait(), 3)
    first = asyncio.create_task(cog.revoke.callback(cog, vc_ctx, 123))
    try:
        await asyncio.wait_for(first_closing.wait(), 3)
        await asyncio.wait_for(cog.revoke.callback(cog, vc_ctx, 456), 3)
        assert not first.done()
        assert cog._sessions.active_channel(456) is None
        assert not cog._is_allowed(456)
        assert await cog.config.allowed_guilds() == []
        await callbacks[456](9, bytes(3200), token)
        clients.stt.transcribe.assert_awaited_once()
        clients.engine.respond_voice.assert_not_awaited()
        clients.tts.synthesize.assert_not_awaited()
    finally:
        release.set()
        await first


@pytest.mark.parametrize("operation", ["allow", "revoke"])
async def test_cancelled_permission_command_keeps_saved_and_live_state_in_sync(
    cog, vc_ctx, monkeypatch, operation
):
    guild_id = vc_ctx.guild.id
    if operation == "revoke":
        await cog.allow.callback(cog, vc_ctx, guild_id)
    entered, release = asyncio.Event(), asyncio.Event()
    driver = cog.config._driver
    original = driver.set

    async def delayed_write(*args, **kwargs):
        entered.set()
        await release.wait()
        await original(*args, **kwargs)

    monkeypatch.setattr(driver, "set", delayed_write)
    callback = cog.bot.get_command("voicechat " + operation).callback
    change = asyncio.create_task(callback(cog, vc_ctx, guild_id))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        change.cancel()
        await asyncio.sleep(0)
        assert not change.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(change, 3)
    assert cog._is_allowed(guild_id) == (operation == "allow")
    assert await cog.config.allowed_guilds() == ([guild_id] if operation == "allow" else [])


@pytest.mark.parametrize(
    "username,aliases,accepted,rejected",
    [
        ("샘플봇", [], "샘플봇", ["예시봇", "레드"]),
        ("예시봇", [], "예시봇", ["샘플봇", "레드"]),
        ("예시봇", None, "예시봇", ["샘플봇", "레드"]),
        ("샘플봇", ["Ｒ.ed", "r.ED"], "R.Ed", ["RxEd", "레드"]),
        ("샘플봇", ["레드"], "레드", ["예시봇"]),
        (None, [], "예비이름", ["레드", "샘플봇"]),
        (" " * 2, [], "레드", ["예시봇"]),
        ("x" * 33, ["루비"], "루비", ["x" * 33]),
        ("x" * 33, [], "레드", ["x" * 33]),
    ],
)
async def test_spoken_account_name(
    cog, vc_ctx, monkeypatch, username, aliases, accepted, rejected
):
    from redbot.cogs.voicechat import session
    from redbot.cogs.voicechat.services import Reply

    channel = vc_ctx.author.voice.channel
    vc_ctx.guild.me.voice = SimpleNamespace(channel=channel)
    vc_ctx.guild.me.nick = "서버별명"
    await cog.allow.callback(cog, vc_ctx, vc_ctx.guild.id)
    account = SimpleNamespace(id=11, name=username, global_name="표시이름")
    monkeypatch.setattr(cog.bot._connection, "user", account)
    config = cog.directory / "voicechat.json"
    data = json.loads(config.read_text(encoding="utf-8"))
    if username is None:
        data["name"] = "예비이름"
    if aliases is None:
        del data["aliases"]
    else:
        data["aliases"] = aliases
    config.write_text(json.dumps(data), encoding="utf-8")
    clients = SimpleNamespace(stt=AsyncMock(), engine=AsyncMock(), tts=AsyncMock())
    clients.engine.respond_voice.return_value = services.VoiceDecision(Reply("대답", "happy"), False)
    handle = SimpleNamespace(channel=channel, play_wav=AsyncMock(), close=AsyncMock())
    connect = AsyncMock(return_value=handle)
    monkeypatch.setattr(cog, "_services", AsyncMock(return_value=clients))
    monkeypatch.setattr(cog._sessions, "connect_voice", connect)
    monkeypatch.setattr(session, "STT_INTERVAL", 0)
    await cog.start.callback(cog, vc_ctx)
    receive = connect.await_args.args[1]
    queue = cog._sessions.sessions[vc_ctx.guild.id].queue

    token = await join(cog, vc_ctx)

    async def speak(name):
        clients.stt.transcribe.return_value = f"야 {name} 말 좀 해봐"
        await receive(7, bytes(3200), token)
        await asyncio.wait_for(queue.join(), 2)

    for name in [*rejected, "표시이름"]:
        await speak(name)
        clients.engine.respond_voice.assert_not_awaited()
    await speak(accepted)
    handle.play_wav.assert_awaited_once()


async def test_live_server_names_and_mentions(cog, vc_ctx, monkeypatch):
    from redbot.cogs.voicechat import session
    from redbot.cogs.voicechat.services import Reply

    guild = vc_ctx.guild
    channel = vc_ctx.author.voice.channel
    guild.me.voice = SimpleNamespace(channel=channel)
    guild.me.nick = "산호"
    guild.members = [SimpleNamespace(id=12, bot=True, name="산호", nick=None, global_name=None)]
    monkeypatch.setattr(cog.bot._connection, "user", SimpleNamespace(id=11, name="계정"))
    monkeypatch.setattr(session, "STT_INTERVAL", 0)
    await cog.allow.callback(cog, vc_ctx, guild.id)
    config = cog.directory / "voicechat.json"
    data = json.loads(config.read_text(encoding="utf-8"))
    data["aliases"] = ["별칭"]
    data["phonetic_names"] = ["별램비"]
    data.update(cooldown_seconds=0, followup_seconds=0, split_wait_seconds=0)
    config.write_text(json.dumps(data), encoding="utf-8")
    await cog.names.callback(cog, vc_ctx)
    report = vc_ctx.send.await_args.args[0]
    assert "산호" in report and "⚠" in report and "계정" in report and "별칭" in report
    assert vc_ctx.send.await_args.kwargs["allowed_mentions"].to_dict()["parse"] == []

    clients = SimpleNamespace(stt=AsyncMock(), engine=AsyncMock(), tts=AsyncMock())
    clients.engine.respond_voice.return_value = services.VoiceDecision(Reply("대답", "happy"), False)
    handle = SimpleNamespace(channel=channel, play_wav=AsyncMock(), close=AsyncMock())
    connect = AsyncMock(return_value=handle)
    monkeypatch.setattr(cog, "_services", AsyncMock(return_value=clients))
    monkeypatch.setattr(cog._sessions, "connect_voice", connect)
    await cog.start.callback(cog, vc_ctx)
    receive = connect.await_args.args[1]
    active = cog._sessions.sessions[guild.id]

    token = await join(cog, vc_ctx)

    async def speak(text, calls):
        clients.stt.transcribe.return_value = text
        await receive(7, bytes(3200), token)
        await asyncio.wait_for(active.queue.join(), 2)
        assert clients.engine.respond_voice.await_count == calls

    await speak("산호오늘 점심 추천 좀", 1)
    await speak("산호야라고 말해", 2)
    await speak("산호야!", 3)
    guild.me.nick = "구름"
    monkeypatch.setattr(cog.bot._connection, "user", SimpleNamespace(id=11, name="새봇"))
    config.write_text("{}", encoding="utf-8")
    await cog.names.callback(cog, vc_ctx)
    report = vc_ctx.send.await_args.args[0]
    assert "산호" not in report and "⚠" not in report
    assert all(n in report for n in ("구름", "새봇", "별칭"))
    assert cog._spoken_names(SimpleNamespace(me=None), ("예비",)) == ("새봇",)
    await speak("야 산호 말 좀 해봐", 3)
    await speak("야 계정 말 좀 해봐", 3)
    await speak("구름아, 말 좀 해봐", 4)
    guild.me.nick = None
    await speak("구름아", 4)
    await speak("야 새봇 말 좀 해봐", 5)
    await speak("야 별칭 말 좀 해봐", 6)
    assert "비슷한 발음 허용" not in report
    guild.me.nick = "별램비"
    await cog.names.callback(cog, vc_ctx)
    assert "비슷한 발음 허용" in vc_ctx.send.await_args.args[0]
    await speak("별름비, 안녕?", 7)
    guild.me.nick = "다른봇"
    await speak("별림빅, 안녕?", 7)


async def test_names_require_current_guild_permission(cog, vc_ctx, monkeypatch):
    command = cog.bot.get_command("voicechat names")
    loader = MagicMock()
    monkeypatch.setattr(voicechat.voicechat, "read_settings", loader)
    await command.callback(cog, vc_ctx)
    loader.assert_not_called()
    assert "허용" in vc_ctx.send.await_args.args[0]

    await cog.allow.callback(cog, vc_ctx, vc_ctx.guild.id)
    vc_ctx.send.reset_mock()
    monkeypatch.setattr(cog, "_is_allowed", MagicMock(side_effect=[True, False]))
    await command.callback(cog, vc_ctx)
    loader.assert_called_once()
    vc_ctx.send.assert_not_awaited()


async def test_scope_change_requires_owner_and_fresh_session(cog, vc_ctx, monkeypatch):
    guild, channel = vc_ctx.guild, vc_ctx.author.voice.channel
    guild.me.voice = SimpleNamespace(channel=channel)
    guild.owner_id = 7
    guest = SimpleNamespace(**{**vars(vc_ctx.author), "id": 8})
    guild.get_member = {7: vc_ctx.author, 8: guest}.get
    clients = SimpleNamespace(stt=AsyncMock(), engine=AsyncMock(), tts=AsyncMock())
    monkeypatch.setattr(cog, "_services", AsyncMock(return_value=clients))
    handle = SimpleNamespace(
        channel=channel, close=AsyncMock(), forget=MagicMock(), stop_playback=MagicMock()
    )
    monkeypatch.setattr(cog._sessions, "connect_voice", AsyncMock(return_value=handle))
    await cog.allow.callback(cog, vc_ctx, guild.id)
    await cog.start.callback(cog, vc_ctx)
    session = cog._sessions.sessions[guild.id]
    assert not session.consent_for(7)
    assert not await session.change_consent(8, session.version(8), "join")
    await join(cog, vc_ctx)
    with pytest.raises(commands.CheckFailure):
        await cog.audience.callback(cog, SimpleNamespace(author=guest), guild.id, "participants")
    await cog.audience.callback(cog, vc_ctx, guild.id, "unknown")
    assert session.live()
    await cog.audience.callback(cog, vc_ctx, guild.id, "participants")
    assert session.notice.is_finished() and not session.consents
    assert await cog.config.guild_from_id(456).audience() == "owner"
    await cog.start.callback(cog, vc_ctx)
    new = cog._sessions.sessions[guild.id]
    assert new.session_id != session.session_id and not new.consents
    assert await new.change_consent(8, new.version(8), "join")
    old = new.consent_for(8)
    version = new.version(8)
    cog._observe_policy("voice_state_update", guest, guest.voice, SimpleNamespace(channel=None))
    assert new.consent_for(8) is None
    assert not await new.change_consent(8, version, "join")
    assert await new.change_consent(8, new.version(8), "join")
    await new.receive(8, bytes(3200), old)
    assert new.queue.empty()
    await cog.red_delete_data_for_user(user_id=8)
    assert new.consent_for(8) is None


@pytest.mark.parametrize("change", ["owner", "bot", "permissions", "mute", "policy", "member"])
async def test_policy_loss_expires_consent_and_old_menu(cog, vc_ctx, monkeypatch, change):
    guild, channel = vc_ctx.guild, vc_ctx.author.voice.channel
    guild.me.voice = SimpleNamespace(channel=channel)
    clients = SimpleNamespace(stt=AsyncMock(), engine=AsyncMock(), tts=AsyncMock())
    monkeypatch.setattr(cog, "_services", AsyncMock(return_value=clients))
    handle = SimpleNamespace(channel=channel, close=AsyncMock())
    monkeypatch.setattr(cog._sessions, "connect_voice", AsyncMock(return_value=handle))
    await cog.allow.callback(cog, vc_ctx, guild.id)
    await cog.start.callback(cog, vc_ctx)
    session = cog._sessions.sessions[guild.id]
    token = await join(cog, vc_ctx)
    version = session.version(7)
    if change == "owner":
        cog.bot.owner_ids.remove(7)
    elif change == "bot":
        cog.bot.user.id = 12
    elif change == "permissions":
        channel.permissions_for.side_effect = lambda user: (
            discord.Permissions.none() if user.id == 7 else discord.Permissions.all()
        )
    elif change == "mute":
        vc_ctx.author.voice.mute = True
    elif change == "policy":
        cog.bot._ignored_cache.revision += 2
    elif change == "member":
        guild.get_member = lambda uid: None
    assert not await session.permitted((token,))
    assert not session.consents and not await session.change_consent(7, version, "join")


@pytest.mark.parametrize("move_bot", [False, True])
async def test_dispatch_expires_consent_before_reused_voice_state_returns(
    cog, vc_ctx, monkeypatch, move_bot
):
    guild, channel = vc_ctx.guild, vc_ctx.author.voice.channel
    guild.me.guild = guild
    guild.me.voice = SimpleNamespace(channel=channel)
    member = guild.me if move_bot else vc_ctx.author
    other = SimpleNamespace(id=789)
    guild.get_channel = {channel.id: channel, other.id: other}.get
    guild.get_member = {7: vc_ctx.author, 11: guild.me}.get
    guild._voice_states = {}

    def update(target):
        data = {"user_id": str(member.id), "session_id": "example"}
        event = discord.Guild._update_voice_state(guild, data, target.id)
        member.voice = guild._voice_states[member.id]
        return event

    update(channel)
    await cog.allow.callback(cog, vc_ctx, guild.id)
    services = SimpleNamespace(stt=AsyncMock(), tts=AsyncMock(), engine=AsyncMock())
    monkeypatch.setattr(cog, "_services", AsyncMock(return_value=services))
    handle = SimpleNamespace(channel=channel, close=AsyncMock())
    monkeypatch.setattr(cog._sessions, "connect_voice", AsyncMock(return_value=handle))
    await cog.start.callback(cog, vc_ctx)
    session = cog._sessions.sessions[guild.id]
    token = await join(cog, vc_ctx)
    version = session.version(7)
    await session.receive(7, bytes(3200), token)
    assert not session.queue.empty()
    # 리스너 실행 전에 두 이벤트가 같은 after 객체를 덮어쓴다.
    monkeypatch.setattr(cog.bot, "_schedule_event", MagicMock())
    left = update(other)
    cog.bot.dispatch("voice_state_update", *left)
    returned = update(channel)
    cog.bot.dispatch("voice_state_update", *returned)
    assert left[2] is returned[2] and left[2].channel == channel
    assert session.queue.empty() and session.consent_for(7) is None
    assert not await session.change_consent(7, version, "join")
    await session.receive(7, bytes(3200), token)
    services.stt.transcribe.assert_not_awaited()
    if move_bot:
        assert not session.live()


async def test_frame_guard_observes_permission_loss_before_listener(cog, vc_ctx, monkeypatch):
    guild, channel = vc_ctx.guild, vc_ctx.author.voice.channel
    guild.me.voice = SimpleNamespace(channel=channel)
    clients = SimpleNamespace(stt=AsyncMock(), engine=AsyncMock(), tts=AsyncMock())
    monkeypatch.setattr(cog, "_services", AsyncMock(return_value=clients))
    handle = SimpleNamespace(channel=channel, close=AsyncMock())
    connect = AsyncMock(return_value=handle)
    monkeypatch.setattr(cog._sessions, "connect_voice", connect)
    await cog.allow.callback(cog, vc_ctx, guild.id)
    await cog.start.callback(cog, vc_ctx)
    session = cog._sessions.sessions[guild.id]
    token = await join(cog, vc_ctx)
    session.active = frozenset((token,))
    session.recording = session.capture(token)
    session.playing = True
    can_play = connect.await_args.kwargs["can_play"]
    assert await asyncio.to_thread(can_play)
    with monkeypatch.context() as naming:
        naming.setattr(session, "current_names", lambda: ("새 별명",))
        assert not await asyncio.to_thread(can_play)
    channel.permissions_for.return_value = discord.Permissions.none()
    assert not await asyncio.to_thread(can_play)
    session.playing = False
    session.recording = None
    session.active = frozenset()


async def test_without_transition_observer_voice_start_fails_closed(cog, vc_ctx, monkeypatch):
    await cog.allow.callback(cog, vc_ctx, vc_ctx.guild.id)
    monkeypatch.setattr(cog, "_observers", None)
    prepare = AsyncMock()
    monkeypatch.setattr(cog, "_services", prepare)
    await cog.start.callback(cog, vc_ctx)
    prepare.assert_not_awaited()
    assert "Red 본체" in vc_ctx.send.await_args.args[0]


@pytest.mark.parametrize("change", ["role", "channel", "member", "cog", "default_cog"])
async def test_restoring_permissions_without_yield_never_restores_consent(
    cog, vc_ctx, monkeypatch, change
):
    guild, channel = vc_ctx.guild, vc_ctx.author.voice.channel
    guild.me.voice = SimpleNamespace(channel=channel)
    clients = SimpleNamespace(stt=AsyncMock(), engine=AsyncMock(), tts=AsyncMock())
    monkeypatch.setattr(cog, "_services", AsyncMock(return_value=clients))
    handle = SimpleNamespace(channel=channel, close=AsyncMock())
    monkeypatch.setattr(cog._sessions, "connect_voice", AsyncMock(return_value=handle))
    await cog.allow.callback(cog, vc_ctx, guild.id)
    await cog.start.callback(cog, vc_ctx)
    session = cog._sessions.sessions[guild.id]
    token = await join(cog, vc_ctx)
    version = session.version(7)
    monkeypatch.setattr(cog.bot, "_schedule_event", MagicMock())
    if change == "role":
        state = cog.bot._connection
        data = {"id": "99", "name": "예시", "permissions": str(discord.Permissions.all().value)}
        role = discord.Role(guild=guild, state=state, data=data)
        monkeypatch.setattr(state, "_get_guild", lambda _: guild)
        guild.get_role = lambda _: role
        channel.permissions_for.side_effect = lambda _: role.permissions
        for speak in (False, True):
            permissions = discord.Permissions.all()
            permissions.speak = speak
            data["permissions"] = str(permissions.value)
            state.parse_guild_role_update({"guild_id": str(guild.id), "role": data})
        assert role.permissions.speak
    elif change in ("channel", "member"):
        if change == "channel":
            event = "guild_channel_update"
            original = SimpleNamespace(id=channel.id, guild=guild, category_id=None, overwrites={})
            changed = SimpleNamespace(**{**vars(original), "overwrites": {7: False}})
        else:
            event = "member_update"
            original = SimpleNamespace(id=7, guild=guild, roles=[1], timed_out_until=None)
            changed = SimpleNamespace(**{**vars(original), "roles": []})
        cog.bot.dispatch(event, original, changed)
        cog.bot.dispatch(event, changed, original)
    else:
        cache = cog.bot._disabled_cog_cache
        name = cog.qualified_name
        if change == "cog":
            await cache.disable_cog_in_guild(name, guild.id)
            await cache.enable_cog_in_guild(name, guild.id)
        else:
            await cache.default_disable(name)
            await cache.default_enable(name)
        assert not await cache.cog_disabled_in_guild(name, guild.id)
    assert session.consent_for(7) is None
    assert not await session.permitted((token,))
    assert not await session.change_consent(7, version, "join")
    await session.receive(7, bytes(3200), token)
    assert session.queue.empty()
    clients.stt.transcribe.assert_not_awaited()


@pytest.mark.parametrize("intent", ["guilds", "members", "voice_states"])
async def test_start_requires_permission_and_departure_events(cog, vc_ctx, monkeypatch, intent):
    await cog.allow.callback(cog, vc_ctx, vc_ctx.guild.id)
    monkeypatch.setattr(cog.bot._connection._intents, intent, False)
    await cog.start.callback(cog, vc_ctx)
    assert "인텐트" in vc_ctx.send.await_args.args[0]
    assert not cog._sessions.sessions
