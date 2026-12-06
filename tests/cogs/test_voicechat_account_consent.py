"""봇 계정 동의와 개별 음성 세션의 전송 권한을 함께 검사한다."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from redbot.cogs import voicechat
from redbot.cogs.voicechat import account_consent
from redbot.cogs.voicechat.transport import _VoiceClient
from redbot.core._drivers.json import JsonDriver

from .test_voicechat import cog as cog, vc_ctx as vc_ctx, voice_context


@pytest.fixture
async def notify(cog, monkeypatch):
    audience = cog.config.guild_from_id(123).audience
    previous = await audience()
    await audience.set("owner")
    notice = AsyncMock()
    monkeypatch.setattr(account_consent, "notify_auto", notice)
    yield notice
    await cog.config.clear_all_users()
    await audience.set(previous)


@pytest.fixture
def start(cog, vc_ctx, monkeypatch, notify):
    clients = SimpleNamespace(stt=AsyncMock(), engine=AsyncMock(), tts=AsyncMock())

    async def connect(channel, callback, **kwargs):
        return SimpleNamespace(
            channel=channel,
            close=AsyncMock(),
            forget=MagicMock(),
            stop_playback=MagicMock(),
            on_leave=kwargs["on_leave"],
        )

    async def start_session(guild_id=123, *, guest=False, cog=cog):
        monkeypatch.setattr(cog, "_services", AsyncMock(return_value=clients))
        monkeypatch.setattr(cog._sessions, "connect_voice", connect)
        ctx = vc_ctx if guild_id == vc_ctx.guild.id else voice_context(cog, guild_id, guild_id + 1)
        channel = ctx.author.voice.channel
        ctx.guild.me.voice = SimpleNamespace(channel=channel)
        if guest:
            ctx.guild.owner_id = ctx.author.id
            member = SimpleNamespace(**{**vars(ctx.author), "id": 8})
            channel.members.append(member)
            ctx.guild.get_member = {7: ctx.author, 8: member}.get
        await cog.allow.callback(cog, ctx, guild_id)
        await cog.start.callback(cog, ctx)
        return cog._sessions.sessions[guild_id]

    return start_session


async def _change(cog, action, session=None, uid=7):
    return await cog._accounts.change(
        uid,
        cog._accounts.version(uid),
        action,
        session=session,
        version=session.version(uid) if session else None,
    )


async def _wait(session):
    if session.invitations:
        await asyncio.wait_for(asyncio.gather(*session.invitations.values()), timeout=3)


def _move(cog, member, channel):
    before = member.voice
    member.voice = SimpleNamespace(channel=channel, mute=False, suppress=False)
    cog._observe_policy("voice_state_update", member, before, member.voice)


async def test_always_joins_another_server_without_recording(cog, start, notify):
    first = await start()
    assert await _change(cog, "always", first)
    assert await _change(cog, "record", first)
    first_token = first.consent_for(7)
    assert first_token.record_transcript
    first.remember(first.loop.time(), "가상 대화", frozenset((first_token,)))
    assert await cog.config.user_from_id(7).voice_opt_ins() == {"11": "v1"}

    second = await start(456)
    await _wait(second)
    notify.assert_awaited_with(cog, second, second.channel.guild.get_member(7))
    second_token = second.consent_for(7)
    assert second_token is not first_token and not second_token.record_transcript
    assert first.consent_for(7) is first_token
    assert not second.history
    assert await _change(cog, "revoke")
    assert not await cog.config.user_from_id(7).voice_opt_ins()
    assert not first.history
    for session, old_token in ((first, first_token), (second, second_token)):
        assert session.consent_for(7) is None
        await session.receive(7, bytes(3200), old_token)
        assert session.queue.empty()


async def test_pause_survives_reentry_but_not_a_new_session(cog, start, notify):
    session = await start()
    assert await _change(cog, "always", session)
    assert await _change(cog, "record", session)
    stale = session.version(7)
    assert await _change(cog, "leave", session)
    member = session.channel.guild.get_member(7)
    notify.reset_mock()
    _move(cog, member, None)
    _move(cog, member, session.channel)
    await _wait(session)
    assert cog._accounts.enabled(7) and 7 in session.paused
    assert session.consent_for(7) is None
    notify.assert_not_awaited()
    assert not await cog._accounts.change(
        7, cog._accounts.version(7), "record", session=session, version=stale
    )
    assert await _change(cog, "join", session)
    assert not session.consent_for(7).record_transcript
    assert await _change(cog, "leave", session)
    await cog._sessions.stop(123)
    fresh = await start()
    await _wait(fresh)
    assert not fresh.consent_for(7).record_transcript


async def test_auto_entry_uses_fresh_token_and_does_not_bypass_audience(cog, start, notify):
    assert await _change(cog, "always", uid=8)
    session = await start(guest=True)
    await _wait(session)
    assert not session.consents
    notify.assert_not_awaited()
    member = session.channel.guild.get_member(7)
    _move(cog, member, None)
    assert await _change(cog, "always")
    await _wait(session)
    assert session.consent_for(7) is None
    _move(cog, member, session.channel)
    await _wait(session)
    assert not session.consent_for(7).record_transcript
    assert await _change(cog, "record", session)
    old = session.consent_for(7)
    _move(cog, member, None)
    _move(cog, member, session.channel)
    await _wait(session)
    assert session.consent_for(7) is not old
    assert not session.consent_for(7).record_transcript
    assert session.consent_for(8) is None
    await session.receive(7, bytes(3200), old)
    assert session.queue.empty()


async def test_failed_automatic_notice_needs_manual_join(cog, start, notify):
    assert await _change(cog, "always")
    notify.side_effect = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "")
    session = await start()
    await _wait(session)
    notify.assert_awaited_once()
    assert cog._accounts.enabled(7) and session.consent_for(7) is None
    assert await _change(cog, "join", session)
    assert not session.consent_for(7).record_transcript


@pytest.mark.parametrize("action", ["leave", "revoke", "delete", "permission"])
async def test_late_notice_never_reinstates_participation(cog, start, notify, action):
    waiting, release = asyncio.Event(), asyncio.Event()

    async def delayed(*args):
        waiting.set()
        # 취소 전에 Discord가 이미 알림을 받았다면 뒤늦게 성공할 수 있다.
        try:
            await release.wait()
        except asyncio.CancelledError:
            await release.wait()

    notify.side_effect = delayed
    assert await _change(cog, "always")
    session = await start()
    await asyncio.wait_for(waiting.wait(), 3)
    task = session.invitations[7]
    try:
        assert session.consent_for(7) is None
        if action == "delete":
            await asyncio.wait_for(cog.red_delete_data_for_user(user_id=7), 3)
        elif action == "permission":
            session.channel.guild.get_member(7).voice.mute = True
        else:
            assert await asyncio.wait_for(_change(cog, action, session), 3)
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 3)
    assert not session.consents
    assert cog._accounts.enabled(7) == (action in ("leave", "permission"))


async def test_opt_in_survives_reload_but_is_scoped_to_the_current_bot(cog, vc_ctx, notify):
    bot = cog.bot
    assert await _change(cog, "always")
    old_version = cog._accounts.version(7)
    await bot.remove_cog("VoiceChat")
    await voicechat.setup(bot)
    fresh = bot.get_cog("VoiceChat")
    assert fresh._accounts.enabled(7) and not fresh._accounts.enabled(8)
    assert not await fresh._accounts.change(7, old_version, "revoke")
    bot.user.id = 12
    assert not fresh._accounts.enabled(7)
    assert await _change(fresh, "always")
    assert await _change(fresh, "revoke")
    assert await fresh.config.user_from_id(7).voice_opt_ins() == {"11": "v1"}
    bot.user.id = 11
    assert fresh._accounts.enabled(7)
    stale = fresh._accounts.version(7)
    await fresh.red_delete_data_for_user(user_id=7)
    assert not fresh._accounts.enabled(7)
    assert not await fresh.config.user_from_id(7).voice_opt_ins()
    assert not await fresh._accounts.change(7, stale, "always")


async def test_revoke_preserves_other_settings_and_unknown_consent_is_inactive(
    cog, vc_ctx, notify
):
    user = cog.config.user_from_id(7)
    await user.set_raw("other_setting", value="보존")
    await user.voice_opt_ins.set({"11": "expired"})
    await cog._accounts.load()
    assert not cog._accounts.enabled(7)
    assert await _change(cog, "always")
    assert await _change(cog, "revoke")
    assert not await user.voice_opt_ins()
    assert await user.get_raw("other_setting") == "보존"


@pytest.mark.parametrize("action", ["revoke", "delete"])
async def test_failed_removal_blocks_auto_entry_and_retry_updates_disk(
    cog, start, notify, monkeypatch, action
):
    driver = cog.config._driver
    if not isinstance(driver, JsonDriver):
        pytest.skip("JSON 드라이버의 메모리와 디스크 간 저장 실패 검사")
    session = await start()
    assert await _change(cog, "always", session)

    async def remove():
        if action == "delete":
            await cog.red_delete_data_for_user(user_id=7)
        else:
            assert await _change(cog, "revoke")

    # JSON 드라이버는 파일에 쓰기 전에 메모리부터 바꾼다.
    with monkeypatch.context() as patch:
        patch.setattr(driver, "_save", AsyncMock(side_effect=OSError))
        with pytest.raises(OSError):
            await remove()
    member = session.channel.guild.get_member(7)
    _move(cog, member, None)
    _move(cog, member, session.channel)
    await _wait(session)
    assert session.consent_for(7) is None
    notify.assert_not_awaited()

    await remove()
    assert not cog._accounts.enabled(7)
    assert 7 not in await cog.config.all_users()
    saved = json.loads(driver.data_path.read_bytes())
    assert "7" not in saved[str(cog.config.unique_identifier)].get("USER", {})


@pytest.mark.parametrize("deleting", [False, True])
async def test_cancellation_or_deletion_while_always_is_being_saved(
    cog, start, monkeypatch, deleting
):
    session = await start()
    driver = cog.config._driver
    original = driver.set
    waiting, release = asyncio.Event(), asyncio.Event()

    async def slow_save(*args, **kwargs):
        waiting.set()
        await release.wait()
        await original(*args, **kwargs)

    monkeypatch.setattr(driver, "set", slow_save)
    marker = cog._accounts.version(7)
    opt_in = asyncio.create_task(_change(cog, "always", session))
    deletion = None
    try:
        await asyncio.wait_for(waiting.wait(), 3)
        if deleting:
            deletion = asyncio.create_task(cog.red_delete_data_for_user(user_id=7))
            async with asyncio.timeout(3):
                while cog._accounts.version(7) is marker:
                    await asyncio.sleep(0)
        else:
            opt_in.cancel()
        assert not session.consents
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(opt_in, return_exceptions=True), 3)
        if deletion is not None:
            await asyncio.wait_for(deletion, 3)
    if deleting:
        assert not opt_in.result() and not session.consents
        assert 7 not in await cog.config.all_users()
    else:
        assert opt_in.cancelled()
        assert not session.consent_for(7).record_transcript
        assert await cog.config.user_from_id(7).voice_opt_ins() == {"11": "v1"}
    assert cog._accounts.enabled(7) != deleting


async def test_global_revoke_stops_both_sessions_before_storage_unlocks(cog, start, notify):
    first = await start()
    assert await _change(cog, "always", first)
    second = await start(456)
    await _wait(second)
    assert first.consent_for(7) and second.consent_for(7)
    async with cog._accounts._writes:
        revoke = asyncio.create_task(_change(cog, "revoke", second))
        await asyncio.sleep(0)
        assert not revoke.done()
        assert not first.consent_for(7) and not second.consent_for(7)
        assert not await _change(cog, "join", first)
    assert await asyncio.wait_for(revoke, 3)
    assert not cog._accounts.enabled(7)


@pytest.mark.parametrize("from_other_guild", [False, True])
async def test_reregistering_elsewhere_does_not_rejoin_a_paused_session(
    cog, start, from_other_guild
):
    first = await start()
    assert await _change(cog, "always", first)
    assert await _change(cog, "leave", first)
    assert await _change(cog, "revoke")
    second = await start(456)
    assert await _change(cog, "always", second if from_other_guild else None)
    await _wait(first)
    await _wait(second)
    assert not second.consent_for(7).record_transcript
    assert 7 in first.paused and first.consent_for(7) is None
    assert await _change(cog, "join", first)
    assert 7 not in first.paused and not first.consent_for(7).record_transcript


async def test_failed_revoke_stays_blocked_across_cog_reload(cog, start, notify, monkeypatch):
    first = await start()
    assert await _change(cog, "always", first)
    # 드라이버가 쓰기 전 실패하면 다음 Cog도 저장소에서 기존 동의를 읽는다.
    with monkeypatch.context() as patch:
        patch.setattr(cog.config._driver, "set", AsyncMock(side_effect=OSError))
        with pytest.raises(OSError):
            await _change(cog, "revoke")
    assert first.consent_for(7) is None
    bot = cog.bot
    await bot.remove_cog("VoiceChat")
    await voicechat.setup(bot)
    fresh = bot.get_cog("VoiceChat")
    assert await fresh.config.user_from_id(7).voice_opt_ins() == {"11": "v1"}
    second = await start(456, cog=fresh)
    await _wait(second)
    assert second.consent_for(7) is None
    notify.assert_not_awaited()
    assert await _change(fresh, "revoke")
    assert not await fresh.config.user_from_id(7).voice_opt_ins()
    assert await _change(fresh, "always", second)
    assert not second.consent_for(7).record_transcript


async def test_dm_revoke_follows_user_to_another_guild_until_account_changes(cog, start):
    first = await start()
    assert await _change(cog, "always", first)
    dm_marker = cog._accounts.version(7)
    _move(cog, first.channel.guild.get_member(7), None)
    second = await start(456)
    await _wait(second)
    assert first.consent_for(7) is None and second.consent_for(7)
    assert await cog._accounts.change(7, dm_marker, "revoke", session=None)
    assert not cog._accounts.enabled(7) and second.consent_for(7) is None
    assert await _change(cog, "always", second)
    token = second.consent_for(7)
    assert not await cog._accounts.change(7, dm_marker, "revoke", session=None)
    assert cog._accounts.enabled(7) and token is not None and second.consent_for(7) is token


async def _media_connect(session, ids):
    ws = SimpleNamespace(CLIENT_DISCONNECT=13, CLIENTS_CONNECT=11, SPEAKING=5)
    client = SimpleNamespace(gateway=ws, handle=session.handle)
    await _VoiceClient._voice_event(client, ws, {"op": 11, "d": {"user_ids": ids}})


@pytest.mark.parametrize("moves", [1, 2])
async def test_late_voice_disconnect_reinvites_only_the_always_participant(
    cog, start, notify, moves
):
    await cog.config.guild_from_id(123).audience.set("participants")
    session = await start(guest=True)
    assert await _change(cog, "always", session)
    assert await _change(cog, "record", session)
    old_token = session.consent_for(7)
    assert await _change(cog, "join", session, uid=8)
    pending, retry = asyncio.Event(), asyncio.Event()

    async def notice(*args):
        if not pending.is_set():
            pending.set()
            await asyncio.Event().wait()
        retry.set()

    notify.side_effect = notice
    for uid in (7, 8):
        member = session.channel.guild.get_member(uid)
        for _ in range(moves):
            _move(cog, member, None)
            _move(cog, member, session.channel)
    await asyncio.wait_for(pending.wait(), 3)
    stale = session.version(7)
    # Discord의 음성 연결에서 늦게 도착한 퇴장 통지가 재입장 알림을 취소한다.
    for _ in range(moves):
        session.handle.on_leave(7)
        session.handle.on_leave(8)
    assert not session.consents
    assert not session.accept_invitation(7, stale)
    await _media_connect(session, [None, True, "７", "-7", "7" * 100])
    assert not session.invitations
    await _media_connect(session, ["7", "8"])
    await asyncio.wait_for(retry.wait(), 3)
    await _wait(session)
    assert notify.await_count == 2
    assert all(call.args[2].id == 7 for call in notify.await_args_list)
    assert session.consent_for(8) is None
    assert session.consent_for(7) is not old_token
    assert not session.consent_for(7).record_transcript


async def test_late_disconnects_after_failed_dm_wait_for_media_reconnect(cog, start, notify):
    session = await start()
    assert await _change(cog, "always", session)
    member = session.channel.guild.get_member(7)
    for failure in (PermissionError(), None):
        notify.side_effect = failure
        _move(cog, member, None)
        _move(cog, member, session.channel)
        await _wait(session)
        assert (session.consent_for(7) is None) == (failure is not None)
    old = session.consent_for(7)
    session.handle.on_leave(7)
    session.handle.on_leave(7)
    assert not session.invitations and not session.consents
    await _media_connect(session, ["7", "7"])
    await _wait(session)
    assert notify.await_count == 3
    assert session.consent_for(7) is not old
    assert not session.consent_for(7).record_transcript


async def test_early_voice_disconnect_requires_evidence_of_reentry(cog, start, notify):
    session = await start()
    assert await _change(cog, "always", session)
    assert await _change(cog, "record", session)
    member = session.channel.guild.get_member(7)
    session.handle.on_leave(7)
    # 서버 캐시에 아직 같은 채널이 남아 있어도 재입장으로 간주하지 않는다.
    assert member.voice.channel == session.channel
    await _wait(session)
    notify.assert_not_awaited()
    assert session.consent_for(7) is None

    _move(cog, member, None)
    _move(cog, member, session.channel)
    await _wait(session)
    notify.assert_awaited_once_with(cog, session, member)
    assert not session.consent_for(7).record_transcript


async def test_other_bot_cannot_clear_a_pending_revocation(cog, start, notify, monkeypatch):
    assert await _change(cog, "always")
    with monkeypatch.context() as patch:
        patch.setattr(cog.config._driver, "set", AsyncMock(side_effect=OSError))
        with pytest.raises(OSError):
            await _change(cog, "revoke")
    assert cog._accounts.blocked(7)
    cog.bot.user.id = 12
    assert not cog._accounts.blocked(7)
    assert await _change(cog, "always")
    assert await _change(cog, "revoke")
    assert await cog.config.user_from_id(7).voice_opt_ins() == {"11": "v1"}

    cog.bot.user.id = 11
    assert cog._accounts.blocked(7) and not cog._accounts.enabled(7)
    session = await start()
    await _wait(session)
    notify.assert_not_awaited()
    assert session.consent_for(7) is None
    assert await _change(cog, "revoke")
    assert not cog._accounts.blocked(7)
    assert not await cog.config.user_from_id(7).voice_opt_ins()
