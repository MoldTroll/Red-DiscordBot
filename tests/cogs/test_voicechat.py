import asyncio
import json
import sys
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from redbot.core import commands

from redbot.cogs import voicechat
from redbot.cogs.voicechat import settings
from redbot.cogs.voicechat.voicechat import NOTICE, VoiceChat
from redbot.core._drivers import json as json_driver


@pytest.fixture
async def cog(red):
    red.owner_ids.add(7)
    await voicechat.setup(red)
    try:
        yield red.get_cog("VoiceChat")
    finally:
        loaded = red.get_cog("VoiceChat")
        await red.remove_cog("VoiceChat")
        await loaded.config.clear_all_globals()


@pytest.fixture
def vc_ctx(cog):
    guild = SimpleNamespace(id=123, voice_client=None, me=SimpleNamespace(id=11, voice=None))
    channel = MagicMock(spec=discord.VoiceChannel)
    channel.id = 456
    channel.guild = guild
    channel.send = AsyncMock()
    return SimpleNamespace(
        guild=guild,
        author=SimpleNamespace(id=7, voice=SimpleNamespace(channel=channel)),
        bot=cog.bot,
        cog=cog,
        bot_permissions=discord.Permissions.all(),
        send=AsyncMock(),
    )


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
    ctx.bot.verify_permissions_hooks.assert_not_awaited()
    assert await cog.config.allowed_guilds() == []
    assert (await cog.config.budget())["limit"] == 300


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

    async def connect(target, callback):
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

    async def connect(target, callback):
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
    await callbacks[0](56, bytes(3200))
    services.stt.transcribe.assert_not_awaited()
    before = SimpleNamespace(channel=channel)
    after = SimpleNamespace(channel=object())
    guild.me.guild = guild
    await cog.on_voice_state_update(guild.me, before, after)
    handle.close.assert_awaited_once()
    assert cog._sessions.active_channel(guild.id) is None
    guild.me.voice = before
    await callbacks[0](56, bytes(3200))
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
        services.stt.health.side_effect = leave_previous
    monkeypatch.setattr(cog, "_services", AsyncMock(return_value=services))
    connecting, release = asyncio.Event(), asyncio.Event()
    handle = SimpleNamespace(channel=channel, close=AsyncMock())

    async def connect(target, callback):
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
    assert sum(await asyncio.gather(*(cog._reserve_request() for _ in range(8)))) == 1
    reloaded = VoiceChat(cog.bot)
    assert not await reloaded._reserve_request()
    async with cog.config.budget() as budget:
        budget["month"] = "2000-01"
    assert await reloaded._reserve_request()
    await cog.limit.callback(cog, vc_ctx, 0)
    assert not await cog._reserve_request()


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
    stt, tts, engine = AsyncMock(), AsyncMock(), AsyncMock()
    stt.transcribe.return_value = "야 레드 말 좀 해봐"
    engine.respond.return_value = Reply("테스트 캐릭터의 대답", "happy")
    tts.synthesize.return_value = b"fake-wav"
    workers = MagicMock(side_effect=[stt, tts])
    make_engine = MagicMock(return_value=engine)
    monkeypatch.setattr(settings, "WorkerClient", workers)
    monkeypatch.setattr(settings, "CharacterEngine", make_engine)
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
    assert make_engine.call_args.args[1:] == ("local-gpt", "gpt-4.1-mini")
    stt.health.assert_awaited_once()
    tts.health.assert_awaited_once()
    callback = transport.await_args.args[1]
    await callback(12345, bytes(3200))
    await asyncio.wait_for(played.wait(), 3)
    await cog.stop.callback(cog, vc_ctx)
    engine.respond.assert_awaited_once()
    assert engine.respond.await_args.args[1][-1].text == stt.transcribe.return_value
    tts.synthesize.assert_awaited_once_with(engine.respond.return_value)
    handle.play_wav.assert_awaited_once_with(b"fake-wav")
    assert (await cog.config.budget())["used"] == 1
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
        for secret in (stt.transcribe.return_value, engine.respond.return_value.text, "local-gpt"):
            assert secret not in content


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

    clients.stt.health.side_effect = revoke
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


@pytest.mark.parametrize("action", ["reserve", "limit"])
@pytest.mark.parametrize("failure", [OSError, asyncio.CancelledError])
async def test_budget_read_failure_releases_shared_lock(cog, vc_ctx, monkeypatch, action, failure):
    lock = cog.config.budget.get_lock()
    with monkeypatch.context() as patch:
        patch.setattr(cog.config._driver, "get", AsyncMock(side_effect=failure))
        operation = (
            cog._reserve_request() if action == "reserve" else cog.limit.callback(cog, vc_ctx, 5)
        )
        with pytest.raises(failure):
            await operation
    assert not lock.locked()
    async with asyncio.timeout(2):
        await cog.limit.callback(cog, vc_ctx, 1)
        assert await cog._reserve_request()
        assert not await cog._reserve_request()


@pytest.mark.parametrize("action", ["reserve", "limit"])
async def test_cancelled_budget_commit_keeps_json_writes_serialized(
    cog, vc_ctx, monkeypatch, action
):
    driver = cog.config._driver
    if not isinstance(driver, json_driver.JsonDriver):
        pytest.skip("Red JSON 드라이버의 파일 쓰기를 검증합니다.")
    loop = asyncio.get_running_loop()
    saving, following = asyncio.Event(), asyncio.Event()
    release = threading.Event()
    snapshots = []
    save_json = json_driver._save_json

    def slow_save(path, data):
        snapshot = json.loads(json.dumps(data))
        snapshots.append(snapshot)
        if len(snapshots) == 1:
            loop.call_soon_threadsafe(saving.set)
            if not release.wait(10):
                raise TimeoutError
        save_json(path, snapshot)

    async def allow():
        following.set()
        await cog.allow.callback(cog, vc_ctx, vc_ctx.guild.id)

    monkeypatch.setattr(json_driver, "_save_json", slow_save)
    operation = (
        cog._reserve_request() if action == "reserve" else cog.limit.callback(cog, vc_ctx, 5)
    )
    first = asyncio.create_task(operation)
    tasks = [first]
    lock = cog.config.budget.get_lock()
    try:
        await asyncio.wait_for(saving.wait(), 3)
        first.cancel()
        await asyncio.sleep(0)
        first.cancel()
        second = asyncio.create_task(allow())
        tasks.append(second)
        await asyncio.wait_for(following.wait(), 3)
        assert not first.done()
        assert not second.done()
        assert lock.locked()
        assert len(snapshots) == 1
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)

    assert first.cancelled()
    assert second.exception() is None
    assert not lock.locked()
    assert len(snapshots) == 2
    stored = json.loads(driver.data_path.read_text(encoding="utf-8"))
    values = stored[driver.unique_cog_identifier]["GLOBAL"]
    assert values["allowed_guilds"] == [vc_ctx.guild.id]
    expected = (1, 300) if action == "reserve" else (0, 5)
    assert (values["budget"]["used"], values["budget"]["limit"]) == expected


async def test_revoking_another_guild_does_not_wait_for_slow_disconnect(cog, vc_ctx, monkeypatch):
    first_closing, release, transcribing = asyncio.Event(), asyncio.Event(), asyncio.Event()
    callbacks = {}
    clients = SimpleNamespace(stt=AsyncMock(), engine=AsyncMock(), tts=AsyncMock())

    async def transcribe(pcm):
        transcribing.set()
        await asyncio.Event().wait()

    async def connect(channel, callback):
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
    await callbacks[456](9, bytes(3200))
    await asyncio.wait_for(transcribing.wait(), 3)
    first = asyncio.create_task(cog.revoke.callback(cog, vc_ctx, 123))
    try:
        await asyncio.wait_for(first_closing.wait(), 3)
        await asyncio.wait_for(cog.revoke.callback(cog, vc_ctx, 456), 3)
        assert not first.done()
        assert cog._sessions.active_channel(456) is None
        assert not cog._is_allowed(456)
        assert await cog.config.allowed_guilds() == []
        await callbacks[456](9, bytes(3200))
        clients.stt.transcribe.assert_awaited_once()
        clients.engine.respond.assert_not_awaited()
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
