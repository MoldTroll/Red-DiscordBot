import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from redbot.core import commands
from redbot.core.core_commands import Core

from .test_voicechat_services import model_response
from .test_voicechat_text import MENTION, chat, gateway


@pytest.fixture
async def owner_channel(chat, monkeypatch):
    bot = chat.cog.bot
    bot.owner_ids.add(chat.author.id)
    chat.guild.name = "별빛"
    monkeypatch.setitem(bot._connection._guilds, chat.guild.id, chat.guild)
    monkeypatch.setattr(bot, "command_prefix", ["!"])
    chat.public = AsyncMock()
    monkeypatch.setattr(commands.Context, "send", chat.public)
    await bot.add_cog(Core(bot))
    await chat.cog.allow.callback(chat.cog, chat.owner, chat.guild.id)
    try:
        yield chat
    finally:
        await bot.remove_cog("Core")


async def click(menu, label="설정 열기", **overrides):
    interaction = SimpleNamespace(
        user=menu.ctx.author,
        guild_id=menu.ctx.guild.id,
        channel_id=menu.ctx.channel.id,
        client=menu.assistant.bot,
        response=SimpleNamespace(edit_message=AsyncMock(), send_message=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )
    vars(interaction).update(overrides)
    item = next(item for item in menu.children if item.label == label)
    await item.callback(interaction)
    return interaction


def private_message(interaction):
    interaction.followup.send.assert_awaited_once()
    call = interaction.followup.send.await_args
    assert call.kwargs["ephemeral"] is True
    return call


async def test_output_limit_in_server_only_directs_owner_to_dm(owner_channel, gateway):
    env = owner_channel
    await gateway(env.message(f"{MENTION} 채팅 출력 토큰 한도를 8192로 바꿔줘"))
    reply = private_message(await click(env.public.await_args.kwargs["view"]))
    assert "DM" in reply.args[0] and "view" not in reply.kwargs
    assert await env.cog.config.output_chat() is None
    env.request.assert_not_awaited()


async def test_server_distinguishes_one_reply_from_length_settings(
    owner_channel, gateway, monkeypatch
):
    env = owner_channel
    character = AsyncMock()
    monkeypatch.setattr(env.cog._text, "handle", character)
    for text in ("더 길게 답해줘", "답변은 좀 더 짧게 해줘", "답변을 300자로 해줘", "채팅 답변을 300자로 해줘"):
        message = env.message(f"{MENTION} {text}")
        await gateway(message)
        character.assert_awaited_with(message)
    env.public.assert_not_awaited()
    for text in ("채팅 답변 길이를 800자로 바꿔줘", "앞으로 더 길게 답해줘", "채팅 답변을 300자로 설정해줘"):
        await gateway(env.message(f"{MENTION} {text}"))
        reply = private_message(await click(env.public.await_args.kwargs["view"]))
        assert "DM" in reply.args[0] and "view" not in reply.kwargs
    assert await env.cog.config.reply_chat() is None
    env.request.assert_not_awaited()


@pytest.mark.parametrize("use_prefix", [False, True])
async def test_owner_mention_previews_and_saves_current_guild_privately(
    owner_channel, gateway, use_prefix, monkeypatch
):
    env = owner_channel
    bot = env.cog.bot
    target = env.thread if use_prefix else env.channel
    if use_prefix:
        monkeypatch.setattr(bot, "command_prefix", [f"{MENTION} "])
    await gateway(env.message(f"{MENTION} 임베드 꺼줘", target=target))
    public = env.public.await_args
    assert "임베드" not in public.args[0] and "별빛" not in public.args[0]
    menu = public.kwargs["view"]
    for invalid in ({"guild_id": env.guild.id + 1}, {"user": discord.Object(id=7)}):
        denied = await click(menu, **invalid)
        assert denied.response.send_message.await_args.kwargs["ephemeral"] is True
        denied.followup.send.assert_not_awaited()
        assert not menu.is_finished()
    preview = private_message(await click(menu))
    assert "임베드" in preview.args[0] and str(env.guild.id) in preview.args[0]
    assert await bot._config.guild(env.guild).embeds() is None
    result = private_message(await click(preview.kwargs["view"], "적용"))
    assert "저장" in result.args[0]
    assert await bot._config.guild(env.guild).embeds() is False
    assert await bot._config.embeds() is True
    env.public.assert_awaited_once()
    target.send.assert_not_awaited()
    env.request.assert_not_awaited()
    assert not env.cog._text.channels


async def test_credential_is_never_echoed_or_offered_to_ai(owner_channel, gateway):
    env = owner_channel
    await gateway(env.message(f'{MENTION} 성격에 "API 키는 비공개예시" 추가해줘'))
    public = env.public.await_args
    assert "비공개예시" not in public.args[0]
    refusal = private_message(await click(public.kwargs["view"]))
    assert "비공개예시" not in refusal.args[0]
    assert "인증 정보" in refusal.args[0] and "view" not in refusal.kwargs
    env.request.assert_not_awaited()
    env.channel.send.assert_not_awaited()


async def test_history_confirmation_changes_only_current_guild(owner_channel, gateway):
    env = owner_channel
    await gateway(env.message(f"{MENTION} 이 서버 대화 기록을 10분 6쌍으로 바꿔줘"))
    preview = private_message(await click(env.public.await_args.kwargs["view"]))
    assert "10분" in preview.args[0] and "6쌍" in preview.args[0]
    history = env.cog.config.guild(env.guild).text_history
    assert await history() == {"minutes": 2, "pairs": 9}
    private_message(await click(preview.kwargs["view"], "적용"))
    assert await history() == {"minutes": 10, "pairs": 6}
    assert await env.cog.config.guild_from_id(env.guild.id + 1).text_history() == {
        "minutes": 2,
        "pairs": 9,
    }
    env.public.assert_awaited_once()
    env.request.assert_not_awaited()


async def test_slow_ai_edits_only_private_settings_progress(owner_channel, gateway, monkeypatch):
    env = owner_channel
    monkeypatch.setattr("redbot.cogs.voicechat.text.PROGRESS_DELAY", 0)
    await gateway(env.message(f"{MENTION} 봇 설정 이제부터 임베드 없이 응답해주면 좋겠어"))
    consent = private_message(await click(env.public.await_args.kwargs["view"]))
    appeared = asyncio.Event()
    posted = SimpleNamespace(edit=AsyncMock(), delete=AsyncMock())

    async def show(*args, **kwargs):
        appeared.set()
        return posted

    async def interpret(*args, **kwargs):
        await appeared.wait()
        return json.dumps(model_response({"key": "embeds", "value": "off"})).encode()

    env.request.side_effect = interpret
    followup = SimpleNamespace(send=AsyncMock(side_effect=show))
    async with asyncio.timeout(5):
        progress = private_message(
            await click(consent.kwargs["view"], "AI로 해석", followup=followup)
        )
    assert progress.args[0].startswith("-# 🔨")
    final = posted.edit.await_args.kwargs
    assert "임베드" in final["content"]
    posted.delete.assert_not_awaited()
    env.public.assert_awaited_once()
    env.channel.send.assert_not_awaited()
    assert await env.cog.bot._config.guild(env.guild).embeds() is None
    private_message(await click(final["view"], "적용"))
    assert await env.cog.bot._config.guild(env.guild).embeds() is False


async def test_disabled_guild_rejects_pending_and_new_requests(owner_channel, gateway):
    env = owner_channel
    bot = env.cog.bot
    await gateway(env.message(f"{MENTION} 임베드 꺼줘"))
    preview = private_message(await click(env.public.await_args.kwargs["view"]))
    cache = bot._disabled_cog_cache
    await cache.disable_cog_in_guild(env.cog.qualified_name, env.guild.id)
    try:
        denied = await click(preview.kwargs["view"], "적용")
        denied.followup.send.assert_not_awaited()
        await gateway(env.message(f"{MENTION} 설정 보여줘"))
        env.public.assert_awaited_once()
        env.request.assert_not_awaited()
        assert await bot._config.guild(env.guild).embeds() is None
    finally:
        await cache.enable_cog_in_guild(env.cog.qualified_name, env.guild.id)


async def test_owner_assistant_leaves_unaddressed_and_nonowner_messages_alone(
    owner_channel, gateway, monkeypatch
):
    env = owner_channel
    character = AsyncMock()
    monkeypatch.setattr(env.cog._text, "handle", character)
    for text in ("설정 알려줘", f"{MENTION} 공식 공지 조회해줘"):
        message = env.message(text)
        await gateway(message)
        character.assert_awaited_with(message)
    env.cog.bot.owner_ids.remove(env.author.id)
    env.guild.owner_id = env.author.id
    message = env.message(f"{MENTION} 설정 알려줘")
    await gateway(message)
    character.assert_awaited_with(message)
    env.public.assert_not_awaited()
