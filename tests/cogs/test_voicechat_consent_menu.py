"""Discord에 연결하지 않고 개인 동의 버튼을 누른다."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from redbot.cogs.voicechat.consent_menu import NoticeView, open_menus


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
        change_consent=AsyncMock(return_value=True),
    )


@pytest.fixture
def setup():
    session = _session()
    cog = SimpleNamespace(
        bot=SimpleNamespace(user=SimpleNamespace(id=11)),
        _sessions=SimpleNamespace(sessions={1: session}),
    )
    interaction = SimpleNamespace(
        client=cog.bot,
        guild_id=1,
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


async def test_dm_explains_processing_before_personal_choice(setup):
    cog, session, interaction = setup
    await _open(*setup)
    session.change_consent.assert_not_awaited()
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
        "CLOVA",
        "비용",
        "누구나",
        "최대 10분",
        "삭제",
        "회수할 수 없어요",
    ):
        assert phrase in menu["content"]
    assert "원문" not in " ".join(button.label for button in menu["view"].children)
    interaction.guild_id = None
    for index, (label, action, record) in enumerate(
        (
            ("동의하고 참여", "join", False),
            ("원문 기록에 별도 동의", "record", True),
            ("원문 기록 철회", "no_record", False),
            ("참여 철회", "leave", None),
        )
    ):
        prior = menu["view"]
        session.version.return_value += 1
        session.consent_for.return_value = (
            None if record is None else SimpleNamespace(record_transcript=record)
        )
        await next(b for b in prior.children if b.label == label).callback(interaction)
        session.change_consent.assert_awaited_with(7, 3 + index, action)
        menu = interaction.edit_original_response.await_args.kwargs
        assert menu["view"] is not prior
        assert prior.is_finished()
        assert {b.custom_id for b in menu["view"].children}.isdisjoint(
            b.custom_id for b in prior.children
        )
    assert "미참여" in menu["content"]


async def test_blocked_dm_uses_private_menu_bound_to_channel_and_user(setup):
    _, session, interaction = setup
    interaction.user.send.side_effect = discord.Forbidden(
        SimpleNamespace(status=403, reason=""), ""
    )
    await _open(*setup)
    interaction.response.defer.assert_awaited_once_with(thinking=True, ephemeral=True)
    view = interaction.edit_original_response.await_args.kwargs["view"]
    join = view.children[0]
    await join.callback(interaction)
    interaction.message.flags.ephemeral = True
    interaction.channel_id = 100
    await join.callback(interaction)
    interaction.channel_id = 101
    interaction.user.id = 8
    await join.callback(interaction)
    session.change_consent.assert_not_awaited()
    assert not view.is_finished()
    interaction.user.id = 7
    await join.callback(interaction)
    session.change_consent.assert_awaited_once_with(7, 3, "join")


@pytest.mark.parametrize("mismatch", ["bot", "client", "channel", "guild", "session", "stopped"])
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
    else:
        session.live.return_value = False
    await view.children[0].callback(interaction)
    session.change_consent.assert_not_awaited()


async def test_stale_menu_never_retries_action_with_new_version(setup):
    _, session, interaction = setup
    await _open(*setup)
    view = interaction.user.send.await_args.kwargs["view"]
    interaction.guild_id = None
    session.version.return_value = 9
    session.change_consent.return_value = False
    await view.children[0].callback(interaction)
    session.change_consent.assert_awaited_once_with(7, 3, "join")
    menu = interaction.edit_original_response.await_args.kwargs
    assert "적용하지 않았어요" in menu["content"]
    assert menu["view"].version == 9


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
    other.change_consent.assert_awaited_once_with(7, 3, "join")
    session.change_consent.assert_not_awaited()
    ctx.guild = session.channel.guild
    await open_menus(cog, ctx)
    assert "view" not in ctx.send.await_args.kwargs
