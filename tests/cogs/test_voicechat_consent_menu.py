"""Discord에 연결하지 않고 개인 동의 버튼을 누른다."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from redbot.cogs.voicechat.consent_menu import NoticeView, notify_auto, open_menus


def _session(guild_id=1):
    channel = SimpleNamespace(
        id=guild_id + 100,
        guild=SimpleNamespace(id=guild_id, name="서버"),
        name="친구`\n\u202e방",
    )
    return SimpleNamespace(
        session_id=f"session-{guild_id}",
        channel=channel,
        live=Mock(return_value=True),
        audience="owner",
        timing=SimpleNamespace(followup_seconds=45),
        eligible=AsyncMock(return_value=True),
        version=Mock(return_value=3),
        consent_for=Mock(return_value=None),
        paused=set(),
    )


@pytest.fixture
def setup():
    session = _session()
    cog = SimpleNamespace(
        bot=SimpleNamespace(user=SimpleNamespace(id=11)),
        _sessions=SimpleNamespace(sessions={1: session}),
        _closing=False,
        _accounts=SimpleNamespace(
            enabled=Mock(return_value=False),
            blocked=Mock(return_value=False),
            version=Mock(return_value=object()),
            change=AsyncMock(return_value=True),
        ),
    )
    interaction = SimpleNamespace(
        client=cog.bot,
        guild_id=1,
        channel=Mock(spec=discord.DMChannel),
        channel_id=101,
        response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
        edit_original_response=AsyncMock(),
        user=SimpleNamespace(id=7, send=AsyncMock()),
        message=SimpleNamespace(flags=SimpleNamespace(ephemeral=False)),
    )
    return cog, session, interaction


async def _open(cog, session, interaction):
    notice = NoticeView(cog, session.channel, session.session_id)
    await notice.children[0].callback(interaction)
    notice.stop()


def _buttons(menu):
    return {button.label: button for button in menu["view"].children}


async def test_dm_explains_processing_before_personal_choice(setup):
    cog, session, interaction = setup
    await _open(*setup)
    cog._accounts.change.assert_not_awaited()
    interaction.response.defer.assert_awaited_once_with(thinking=True, ephemeral=True)
    menu = interaction.user.send.await_args.kwargs
    for phrase in (
        "친구방",
        "봇 `이름 없음` (11)",
        "관련 답변을 중단",
        "(101)",
        "봇 오너만",
        "미참여",
        "STT",
        "OpenAI",
        "재생한 봇 답변",
        "45초 안에 이름 없이",
        "다른 참여자",
        "비슷한 발음",
        "voicechat names",
        "CLOVA",
        "비용",
        "누구나",
        "최대 10분",
        "삭제",
        "회수할 수 없어요",
        "다른 서버",
        "읽기 전에도 시작",
        "DM을 보내지 못하면 자동 참여하지 않아요",
        "서버 간에 공유하지 않아요",
        "참여할 때마다 별도 동의",
        "재입장해도 직접 참여하기 전까지",
        "이 봇에 항상 참여 · 꺼짐",
    ):
        assert phrase in menu["content"]
    assert set(_buttons(menu)) == {
        "이번 대화만 참여",
        "이 봇에 항상 참여",
        "모든 서버에서 동의 철회",
        "상태 새로고침",
    }
    interaction.guild_id = None
    for index, (label, action, record) in enumerate(
        (
            ("이번 대화만 참여", "join", False),
            ("원문 기록에 별도 동의", "record", True),
            ("원문 기록 철회", "no_record", False),
            ("이번 대화에서 빠지기", "leave", None),
        )
    ):
        prior = menu["view"]
        session.version.return_value += 1
        session.consent_for.return_value = (
            None if record is None else SimpleNamespace(record_transcript=record)
        )
        await _buttons(menu)[label].callback(interaction)
        cog._accounts.change.assert_awaited_with(
            7, prior.account_version, action, session=session, version=3 + index
        )
        menu = interaction.edit_original_response.await_args.kwargs
        assert menu["view"] is not prior
        assert prior.is_finished()
        assert {b.custom_id for b in menu["view"].children}.isdisjoint(
            b.custom_id for b in prior.children
        )
    assert "미참여" in menu["content"]


async def test_blocked_dm_uses_private_menu_bound_to_channel_and_user(setup):
    cog, session, interaction = setup
    interaction.user.send.side_effect = discord.Forbidden(
        SimpleNamespace(status=403, reason=""), ""
    )
    await _open(*setup)
    interaction.response.defer.assert_awaited_once_with(thinking=True, ephemeral=True)
    view = interaction.edit_original_response.await_args.kwargs["view"]
    assert "이 봇에 항상 참여" not in _buttons(interaction.edit_original_response.await_args.kwargs)
    join = view.children[0]
    await join.callback(interaction)
    interaction.message.flags.ephemeral = True
    interaction.channel_id = 100
    await join.callback(interaction)
    interaction.channel_id = 101
    interaction.user.id = 8
    await join.callback(interaction)
    cog._accounts.change.assert_not_awaited()
    assert not view.is_finished()
    interaction.user.id = 7
    await join.callback(interaction)
    cog._accounts.change.assert_awaited_once_with(
        7, view.account_version, "join", session=session, version=3
    )
    assert "이 봇에 항상 참여" not in _buttons(interaction.edit_original_response.await_args.kwargs)


@pytest.mark.parametrize(
    "mismatch", ["bot", "client", "channel", "guild", "session", "stopped", "closed", "group"]
)
async def test_old_dm_cannot_cross_boundaries(setup, mismatch):
    cog, session, interaction = setup
    await _open(*setup)
    view = interaction.user.send.await_args.kwargs["view"]
    interaction.guild_id = None
    if mismatch == "bot":
        cog.bot.user.id += 1
    elif mismatch == "client":
        interaction.client = object()
    elif mismatch == "channel":
        session.channel.id += 1
    elif mismatch == "guild":
        session.channel.guild.id += 1
    elif mismatch == "session":
        session.session_id = "restarted"
    elif mismatch == "closed":
        cog._closing = True
    elif mismatch == "group":
        interaction.channel = Mock(spec=discord.GroupChannel)
    else:
        session.live.return_value = False
    await view.children[0].callback(interaction)
    cog._accounts.change.assert_not_awaited()


async def test_stale_menu_never_retries_action_with_new_version(setup):
    cog, session, interaction = setup
    await _open(*setup)
    view = interaction.user.send.await_args.kwargs["view"]
    interaction.guild_id = None
    session.version.return_value = 9
    cog._accounts.change.return_value = False
    cog._accounts.version.return_value = object()
    await view.children[0].callback(interaction)
    cog._accounts.change.assert_awaited_once_with(
        7, view.account_version, "join", session=session, version=3
    )
    menu = interaction.edit_original_response.await_args.kwargs
    assert "적용하지 않았어요" in menu["content"]
    assert menu["view"].version == 9
    assert menu["view"].account_version is not view.account_version


async def test_notice_and_dm_only_offer_eligible_sessions(setup):
    cog, session, interaction = setup
    session.eligible.return_value = False
    await _open(*setup)
    interaction.user.send.assert_not_awaited()
    assert "view" not in interaction.edit_original_response.await_args.kwargs
    ctx = SimpleNamespace(
        guild=None, channel=Mock(spec=discord.DMChannel), author=interaction.user, send=AsyncMock()
    )
    other = cog._sessions.sessions[2] = _session(2)
    await open_menus(cog, ctx)
    ctx.send.assert_awaited_once()
    assert ctx.send.await_args.kwargs["view"].guild_id == 2
    session.eligible.return_value = True
    ctx.send.reset_mock()
    await open_menus(cog, ctx)
    assert [call.kwargs["view"].guild_id for call in ctx.send.await_args_list] == [1, 2]
    interaction.guild_id = None
    await ctx.send.await_args.kwargs["view"].children[0].callback(interaction)
    cog._accounts.change.assert_awaited_once_with(
        7, cog._accounts.version.return_value, "join", session=other, version=3
    )
    ctx.guild = session.channel.guild
    await open_menus(cog, ctx)
    assert "view" not in ctx.send.await_args.kwargs


@pytest.mark.parametrize("has_session", [True, False])
async def test_dm_account_controls_work_without_a_session_and_do_not_disclose_others(
    setup, has_session
):
    cog, session, interaction = setup
    session.eligible.return_value = False
    session.channel.guild.name = "보이지 않는 서버"
    if not has_session:
        cog._sessions.sessions.clear()
    interaction.guild_id = None
    ctx = SimpleNamespace(
        guild=None, channel=interaction.channel, author=interaction.user, send=AsyncMock()
    )
    await open_menus(cog, ctx)
    menu = ctx.send.await_args.kwargs
    assert session.channel.guild.name not in menu["content"]
    assert set(_buttons(menu)) == {"이 봇에 항상 참여", "모든 서버에서 동의 철회", "상태 새로고침"}
    assert "호출 전에도" in menu["content"]
    assert "참여할 때마다 별도 동의" in menu["content"]
    for action, label in (("always", "이 봇에 항상 참여"), ("revoke", "모든 서버에서 동의 철회")):
        old = menu["view"].account_version
        cog._accounts.version.return_value = object()
        cog._accounts.enabled.return_value = action == "always"
        await _buttons(menu)[label].callback(interaction)
        cog._accounts.change.assert_awaited_with(7, old, action, session=None, version=None)
        menu = interaction.edit_original_response.await_args.kwargs
        assert session.channel.guild.name not in menu["content"]
    assert "철회했어요" in menu["content"]
    assert "이 봇에 항상 참여 · 꺼짐" in menu["content"]


async def test_auto_dm_offers_an_immediate_exit_and_manual_rejoin_without_recording(setup):
    cog, session, interaction = setup
    cog._accounts.enabled.return_value = True
    interaction.guild_id = None
    await notify_auto(cog, session, interaction.user)
    menu = interaction.user.send.await_args.kwargs
    assert "자동 참여 예정" in menu["content"]
    assert "비슷한 발음" in menu["content"]
    assert "내 전사 원문 기록 꺼짐" in menu["content"]
    assert set(_buttons(menu)) == {"이번 대화에서 빠지기", "모든 서버에서 동의 철회", "상태 새로고침"}
    session.paused.add(7)
    await _buttons(menu)["이번 대화에서 빠지기"].callback(interaction)
    cog._accounts.change.assert_awaited_once_with(
        7, menu["view"].account_version, "leave", session=session, version=3
    )
    menu = interaction.edit_original_response.await_args.kwargs
    assert "이번 대화에서 빠짐" in menu["content"]
    assert "이 봇에 항상 참여 · 켜짐" in menu["content"]
    assert "이번 대화에 참여" in _buttons(menu)
    assert "원문 기록에 별도 동의" not in _buttons(menu)


async def test_auto_notice_does_not_fall_back_to_a_public_message(setup):
    cog, session, interaction = setup
    cog._accounts.enabled.return_value = True
    interaction.user.send.side_effect = discord.Forbidden(
        SimpleNamespace(status=403, reason=""), ""
    )
    with pytest.raises(discord.Forbidden):
        await notify_auto(cog, session, interaction.user)
    cog._accounts.change.assert_not_awaited()


async def test_refresh_before_auto_activation_still_allows_sitting_out(setup):
    cog, session, interaction = setup
    cog._accounts.enabled.return_value = True
    interaction.guild_id = None
    await notify_auto(cog, session, interaction.user)
    await _buttons(interaction.user.send.await_args.kwargs)["상태 새로고침"].callback(interaction)
    menu = interaction.edit_original_response.await_args.kwargs
    assert "이번 대화에서 빠지기" in _buttons(menu)
    assert "원문 기록에 별도 동의" not in _buttons(menu)
    cog._accounts.change.assert_not_awaited()


async def test_dm_only_always_button_rejects_wrong_user_and_channel(setup):
    cog, session, interaction = setup
    await _open(*setup)
    menu = interaction.user.send.await_args.kwargs
    button = _buttons(menu)["이 봇에 항상 참여"]
    interaction.message.flags.ephemeral = True
    await button.callback(interaction)
    interaction.guild_id = None
    interaction.user.id = 8
    await button.callback(interaction)
    cog._accounts.change.assert_not_awaited()
    interaction.user.id = 7
    await button.callback(interaction)
    cog._accounts.change.assert_awaited_once_with(
        7, menu["view"].account_version, "always", session=session, version=3
    )


async def test_long_display_names_leave_room_for_private_menu_and_status_messages(setup):
    cog, session, interaction = setup
    for target in (cog.bot.user, session.channel, session.channel.guild):
        target.name = "🌟" * 100
    session.timing.followup_seconds = 119.12345
    session.paused.add(7)
    await _open(*setup)
    menu = interaction.user.send.await_args.kwargs
    # 대체 메뉴, 충돌 안내, 20자리 식별자에 필요한 길이도 확보한다.
    assert len(menu["content"].encode("utf-16-le")) // 2 < 1850
    assert menu["allowed_mentions"].to_dict()["parse"] == []


async def test_failed_revoke_explains_retry_without_exposing_error_details(setup, caplog):
    _, _, interaction = setup
    await _open(*setup)
    menu = interaction.user.send.await_args.kwargs
    interaction.response.is_done = lambda: True
    interaction.followup = SimpleNamespace(send=AsyncMock())
    await menu["view"].on_error(interaction, OSError("비공개 상세 정보"), _buttons(menu)["모든 서버에서 동의 철회"])
    message = interaction.followup.send.await_args.args[0]
    assert interaction.followup.send.await_args.kwargs == {"ephemeral": True}
    assert "재시작" in message
    assert "모든 서버에서 동의 철회" in message
    assert "다시 눌러" in message
    assert "비공개 상세 정보" not in caplog.text + message


@pytest.mark.parametrize("source", ["auto", "notice"])
@pytest.mark.parametrize("change", ["left", "ended", "new_session", "new_version"])
async def test_private_revoke_survives_server_move_and_session_changes(setup, source, change):
    cog, session, interaction = setup
    cog._accounts.enabled.return_value = True
    if source == "auto":
        await notify_auto(cog, session, interaction.user)
    else:
        await _open(*setup)
    menu = interaction.user.send.await_args.kwargs
    interaction.guild_id = None
    other = cog._sessions.sessions[2] = _session(2)
    other.channel.guild.name = "다른 서버 이름"
    session.channel.name = "변경된 채널 이름"
    if change == "ended":
        del cog._sessions.sessions[1]
    elif change == "new_session":
        session.session_id += "-new"
    else:
        session.version.return_value += 1
        session.eligible.return_value = change == "new_version"
    cog._accounts.enabled.return_value = False
    await _buttons(menu)["모든 서버에서 동의 철회"].callback(interaction)
    cog._accounts.change.assert_awaited_once_with(
        7, menu["view"].account_version, "revoke", session=None, version=None
    )
    response = interaction.edit_original_response.await_args.kwargs
    assert "철회했어요" in response["content"]
    assert other.channel.guild.name not in response["content"]
    assert (session.channel.name in response["content"]) == (change == "new_version")


async def test_old_private_revoke_never_retries_with_new_account_marker(setup):
    cog, session, interaction = setup
    cog._accounts.enabled.return_value = True
    await notify_auto(cog, session, interaction.user)
    menu = interaction.user.send.await_args.kwargs
    interaction.guild_id = None
    cog._sessions.sessions.clear()
    current = cog._accounts.version.return_value = object()
    cog._accounts.change.side_effect = lambda uid, marker, *args, **kwargs: marker is current
    await _buttons(menu)["모든 서버에서 동의 철회"].callback(interaction)
    cog._accounts.change.assert_awaited_once_with(
        7, menu["view"].account_version, "revoke", session=None, version=None
    )
    response = interaction.edit_original_response.await_args.kwargs
    assert "적용하지 않았어요" in response["content"]
    assert "이 봇에 항상 참여 · 켜짐" in response["content"]
    assert response["view"].account_version is current


async def test_private_channel_fallback_revoke_still_requires_original_session(setup):
    cog, session, interaction = setup
    interaction.user.send.side_effect = discord.Forbidden(
        SimpleNamespace(status=403, reason=""), ""
    )
    await _open(*setup)
    menu = interaction.edit_original_response.await_args.kwargs
    interaction.message.flags.ephemeral = True
    session.session_id += "-new"
    await _buttons(menu)["모든 서버에서 동의 철회"].callback(interaction)
    cog._accounts.change.assert_not_awaited()


@pytest.mark.parametrize("has_session", [True, False])
async def test_pending_revoke_only_offers_retry_and_refresh(setup, has_session):
    cog, session, interaction = setup
    cog._accounts.blocked.return_value = True
    if not has_session:
        cog._sessions.sessions.clear()
    interaction.guild_id = None
    ctx = SimpleNamespace(
        guild=None, channel=interaction.channel, author=interaction.user, send=AsyncMock()
    )
    await open_menus(cog, ctx)
    menu = ctx.send.await_args.kwargs
    assert "철회 저장 대기" in menu["content"]
    assert "재시작 전에" in menu["content"]
    assert set(_buttons(menu)) == {"모든 서버에서 동의 철회", "상태 새로고침"}
    cog._accounts.blocked.return_value = False
    await _buttons(menu)["모든 서버에서 동의 철회"].callback(interaction)
    response = interaction.edit_original_response.await_args.kwargs
    assert "철회 저장 대기" not in response["content"]
    assert "철회했어요" in response["content"]
