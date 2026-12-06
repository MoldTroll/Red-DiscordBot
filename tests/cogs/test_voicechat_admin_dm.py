import asyncio
import json
import sys
from itertools import count
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from redbot.cogs import voicechat
from redbot.cogs.voicechat import owner_assistant, services
from redbot.core import data_manager
from redbot.core.core_commands import Core

from .test_voicechat_services import model_response


@pytest.fixture
async def dm_cog(red, monkeypatch, tmp_path):
    # 진행 표시 테스트에서만 실제로 중간 메시지를 기다린다.
    monkeypatch.setattr("redbot.cogs.voicechat.text.PROGRESS_DELAY", 60)
    monkeypatch.setattr(data_manager, "config_file", tmp_path / "config.json")
    monkeypatch.setattr(data_manager, "_instance_name", "dm-test")
    red.owner_ids.add(7)
    await red.set_prefixes(["!"])
    await red.add_cog(Core(red))
    await voicechat.setup(red)
    cog = red.get_cog("VoiceChat")
    for gid in (123, 456):
        guild = MagicMock(spec=discord.Guild)
        guild.id, guild.name, guild.unavailable = gid, "별빛", False
        guild.owner_id = 8
        red._connection._guilds[gid] = guild
    try:
        yield cog
    finally:
        await red.remove_cog("VoiceChat")
        await red.remove_cog("Core")
        await cog.config.clear_all_globals()
        await cog.config.clear_all_guilds()


_MESSAGE_IDS = count(1)


async def ask(cog, text, *, user=7, prefix=None, attachments=(), message_id=None):
    author = SimpleNamespace(id=user, bot=False)
    channel = MagicMock(spec=discord.DMChannel)
    channel.id = 10
    message = SimpleNamespace(
        id=next(_MESSAGE_IDS) if message_id is None else message_id,
        guild=None,
        author=author,
        channel=channel,
        content=text,
        attachments=attachments,
        type=discord.MessageType.default,
        webhook_id=None,
    )
    ctx = SimpleNamespace(
        bot=cog.bot,
        guild=None,
        author=author,
        channel=channel,
        message=message,
        command=None,
        prefix=prefix,
        send=AsyncMock(),
    )
    await cog.on_unhandled_message(ctx)
    return ctx


def view(ctx):
    return ctx.send.await_args.kwargs["view"]


def set_dm_chat_model(cog, model):
    path = cog.directory / "voicechat.json"
    config = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({**config, "model": model}), encoding="utf-8")


async def click(ctx, label="적용", *, menu=None, **changes):
    interaction = SimpleNamespace(
        guild_id=None,
        channel_id=ctx.channel.id,
        client=ctx.bot,
        user=ctx.author,
        response=SimpleNamespace(send_message=AsyncMock(), edit_message=AsyncMock()),
    )
    vars(interaction).update(changes)
    items = (view(ctx) if menu is None else menu).children
    if isinstance(label, int):
        item = next(i for i in items if isinstance(i, discord.ui.Select))
        item._refresh_state(interaction, {"values": [str(label)]})
    else:
        item = next(i for i in items if getattr(i, "label", None) == label)
    await item.callback(interaction)
    return interaction.response


async def test_dm_requires_bot_owner_and_ignores_commands_and_unrelated_messages(dm_cog):
    for text, kwargs in [
        ("설정 알려줘", {"user": 8}),
        ("채팅 모델 알려줘", {"user": 8}),
        ("생각 깊이는 어느정도야", {"user": 8}),
        ("전역설정 보고싶은데", {"user": 8}),
        ("일반 채팅 추론 수준을 high로 변경해줘", {"user": 8}),
        ("전역 임베드 꺼줘", {"user": 8}),
        ("설정 알려줘", {"prefix": "!"}),
        ("설정 알려줘", {"attachments": [object()]}),
        ("오늘 저녁에 봐", {}),
    ]:
        ctx = await ask(dm_cog, text, **kwargs)
        ctx.send.assert_not_awaited()
    ctx = await ask(dm_cog, "전역 접두사 알려줘")
    assert "!" in ctx.send.await_args.args[0]
    assert "view" not in ctx.send.await_args.kwargs
    assert dm_cog._budget.report()["totals"]["requests"] == 0


async def test_dm_chat_model_reads_instance_setting_without_key_or_changes(dm_cog):
    path = dm_cog.directory / "voicechat.json"
    config = json.loads(path.read_text(encoding="utf-8"))
    config.update(model="gpt-6-luna", openai_key_file="missing.key")
    path.write_text(json.dumps(config), encoding="utf-8")
    original = path.read_bytes()
    ctx = await ask(dm_cog, "너 지금 채팅 대화 모델 알고싶어")
    assert "gpt-6-luna" in ctx.send.await_args.args[0]
    assert "missing.key" not in ctx.send.await_args.args[0]
    assert "view" not in ctx.send.await_args.kwargs
    ctx = await ask(dm_cog, "서버 123 검색 요약 모델은 뭐야?")
    assert "gpt-6.2-sol" in ctx.send.await_args.args[0]
    assert "high" in ctx.send.await_args.args[0]
    assert path.read_bytes() == original
    config["model"] = "invalid @everyone"
    path.write_text(json.dumps(config), encoding="utf-8")
    ctx = await ask(dm_cog, "채팅 모델 알려줘")
    assert "모델 이름" in ctx.send.await_args.args[0]
    assert "invalid" not in ctx.send.await_args.args[0]
    assert dm_cog._budget.report()["totals"]["requests"] == 0


async def test_dm_effort_follows_summary_reads_only_for_the_same_owner(dm_cog):
    dm_cog.bot.owner_ids.add(8)
    ctx = await ask(dm_cog, "요약 모델 알려줘")
    await click(ctx, 456)
    ctx = await ask(dm_cog, "생각 깊이는 어느정도야")
    response = ctx.send.await_args.args[0]
    assert "456" in response and "요약" in response and "high" in response
    assert "view" not in ctx.send.await_args.kwargs

    ctx = await ask(dm_cog, "추론 수준은 어느정도야", user=8)
    assert "채팅" in ctx.send.await_args.args[0] and "456" not in ctx.send.await_args.args[0]
    ctx = await ask(dm_cog, "추론 수준을 낮게 설정해줘")
    assert "456" in ctx.send.await_args.args[0] and "요약" in ctx.send.await_args.args[0]
    assert (await dm_cog.config.guild_from_id(456).lookup())["effort"] == "high"
    await click(ctx)
    assert (await dm_cog.config.guild_from_id(456).lookup())["effort"] == "low"
    assert await dm_cog.config.chat_effort_override() is None


async def test_dm_explicit_scope_overrides_effort_context(dm_cog):
    await ask(dm_cog, "서버 123 요약 모델 알려줘")
    ctx = await ask(dm_cog, "전역 추론 수준 알려줘")
    assert "채팅" in ctx.send.await_args.args[0]
    ctx = await ask(dm_cog, "서버 456 추론 수준 알려줘")
    assert "456" in ctx.send.await_args.args[0] and "요약" in ctx.send.await_args.args[0]
    await ask(dm_cog, "지금 무슨 모델 써?")
    ctx = await ask(dm_cog, "추론 수준은 어느정도야")
    assert "채팅" in ctx.send.await_args.args[0]
    ctx = await ask(dm_cog, "요약 추론 수준 알려줘")
    assert any(isinstance(i, discord.ui.Select) for i in view(ctx).children)


async def test_dm_effort_followup_rechecks_server_command_permission(dm_cog):
    await ask(dm_cog, "서버 123 요약 모델 알려줘")
    dm_cog.bot.get_command("voicechat lookup").disable_in(dm_cog.bot.get_guild(123))
    ctx = await ask(dm_cog, "생각 깊이는 어느정도야")
    assert "high" not in ctx.send.await_args.args[0]
    assert "비활성" in ctx.send.await_args.args[0]


@pytest.mark.parametrize("reason", ["expired", "erased"])
async def test_dm_summary_read_context_is_temporary(dm_cog, monkeypatch, reason):
    if reason == "expired":
        monkeypatch.setattr(owner_assistant, "_READ_TTL", 0.01)
    await ask(dm_cog, "서버 123 요약 모델 알려줘")
    if reason == "expired":
        await asyncio.sleep(0.03)
    else:
        await dm_cog.red_delete_data_for_user(requester="user_strict", user_id=7)
    assert 7 not in dm_cog._assistant._recent_settings
    ctx = await ask(dm_cog, "생각 깊이는 어느정도야")
    assert "채팅" in ctx.send.await_args.args[0]


async def test_dm_chat_effort_levels_and_reset_need_confirmation(dm_cog):
    model = "gpt-6.1-terra"
    set_dm_chat_model(dm_cog, model)
    setting = dm_cog.config.chat_effort_override
    previous = None
    for level in ("none", "low", "medium", "high", "xhigh", "max"):
        ctx = await ask(dm_cog, f"일반 채팅 추론 수준을 {level}로 바꿔줘")
        assert level in ctx.send.await_args.args[0]
        assert await setting() == previous
        await click(ctx)
        previous = {"model": model, "effort": level}
        assert await setting() == previous
        ctx = await ask(dm_cog, "채팅 모델과 생각 깊이 알려줘")
        response = ctx.send.await_args.args[0]
        assert model in response and "추론 수준" in response
        assert f"({level}) · 직접 지정" in response

    ctx = await ask(dm_cog, "전역 추론 수준을 기본값으로 되돌려줘")
    assert await setting() == previous
    await click(ctx)
    assert await setting() is None
    ctx = await ask(dm_cog, "생각 깊이는 어느정도야")
    assert "(medium)" in ctx.send.await_args.args[0] and "기본" in ctx.send.await_args.args[0]
    assert dm_cog._budget.report()["totals"]["requests"] == 0


async def test_dm_chat_effort_rejects_unsupported_model(dm_cog):
    set_dm_chat_model(dm_cog, "gpt-4.1-mini")
    ctx = await ask(dm_cog, "일반 채팅 추론 수준을 high로 바꿔줘")
    assert "기본값" in ctx.send.await_args.args[0]
    assert "view" not in ctx.send.await_args.kwargs
    assert await dm_cog.config.chat_effort_override() is None


@pytest.mark.parametrize("cause", ["model_changed", "setting_changed", "owner_revoked"])
async def test_dm_chat_effort_rechecks_model_setting_and_owner(dm_cog, cause):
    set_dm_chat_model(dm_cog, "gpt-6.1-terra")
    ctx = await ask(dm_cog, "일반 채팅 추론 수준을 high로 바꿔줘")
    if cause == "model_changed":
        set_dm_chat_model(dm_cog, "gpt-6.2-sol")
    elif cause == "setting_changed":
        await dm_cog.config.chat_effort_override.set({"model": "gpt-6.1-terra", "effort": "low"})
    else:
        dm_cog.bot.owner_ids.remove(ctx.author.id)
    expected = await dm_cog.config.chat_effort_override()
    await click(ctx)
    assert await dm_cog.config.chat_effort_override() == expected


async def test_dm_confirmation_is_single_use_and_bound_to_requester_and_channel(dm_cog):
    bot = dm_cog.bot
    bot.owner_ids.add(8)
    ctx = await ask(dm_cog, "전역 접두사를 ?로 바꿔줘")
    menu = view(ctx)
    assert await bot._config.prefix() == ["!"]
    for invalid in (
        {"user": discord.Object(8)},
        {"channel_id": 11},
        {"guild_id": 123},
        {"client": None},
    ):
        response = await click(ctx, **invalid)
        response.send_message.assert_awaited_once()
        assert not menu.is_finished()
    await click(ctx, "취소")
    await click(ctx, menu=menu)
    assert await bot._config.prefix() == ["!"]
    ctx = await ask(dm_cog, "전역 접두사를 ?로 바꿔줘")
    menu = view(ctx)
    replies = await asyncio.gather(click(ctx, menu=menu), click(ctx, menu=menu))
    assert sum(r.edit_message.await_count for r in replies) == 1
    assert await bot._config.prefix() == ["?"]


@pytest.mark.parametrize("cause", ["expired", "superseded", "revoked", "disabled", "stale"])
async def test_dm_confirmation_rechecks_authority_deadline_and_snapshot(dm_cog, cause):
    bot = dm_cog.bot
    ctx = await ask(dm_cog, "전역 접두사를 ?로 바꿔줘")
    menu = view(ctx)
    if cause == "expired":
        menu.deadline = 0
    elif cause == "superseded":
        await ask(dm_cog, "전역 임베드 꺼줘")
    elif cause == "revoked":
        bot.owner_ids.remove(ctx.author.id)
    elif cause == "disabled":
        bot.get_command("set prefix").enabled = False
    else:
        await bot.set_prefixes(["."])
    await click(ctx, menu=menu)
    assert await bot._config.prefix() == (["."] if cause == "stale" else ["!"])
    if cause == "revoked":
        ctx.send.assert_awaited_once()


async def test_dm_duplicate_server_names_require_selection_then_confirmation(dm_cog):
    bot = dm_cog.bot
    ctx = await ask(dm_cog, "별빛 서버에서 임베드 꺼줘")
    select = next(i for i in view(ctx).children if isinstance(i, discord.ui.Select))
    assert {opt.value for opt in select.options} == {"123", "456"}
    await click(ctx, 456)
    assert "456" in ctx.send.await_args.args[0]
    assert await bot._config.guild_from_id(456).embeds() is None
    await click(ctx)
    assert await bot._config.guild_from_id(456).embeds() is False
    assert await bot._config.guild_from_id(123).embeds() is None
    assert await bot._config.embeds() is True

    bot.get_command("embedset").disable_in(bot.get_guild(456))
    ctx = await ask(dm_cog, "서버 456 임베드 켜줘")
    assert "비활성" in ctx.send.await_args.args[0]
    assert "view" not in ctx.send.await_args.kwargs


async def test_dm_does_not_assume_a_scope_or_fall_back_to_global(dm_cog):
    ctx = await ask(dm_cog, "임베드 꺼줘")
    select = next(i for i in view(ctx).children if isinstance(i, discord.ui.Select))
    assert {opt.value for opt in select.options} == {"global", "123", "456"}
    for text in ("서버 999 임베드 꺼줘", "서버 123 월 예산을 5달러로 설정해줘"):
        ctx = await ask(dm_cog, text)
        assert "서버" in ctx.send.await_args.args[0]
        assert "view" not in ctx.send.await_args.kwargs
    assert await dm_cog.bot._config.embeds() is True
    assert dm_cog._budget.report()["dollar_limit"] is None


async def test_dm_voice_settings_use_existing_server_policy(dm_cog):
    await click(await ask(dm_cog, "서버 123 대화 허용해줘"))
    assert dm_cog._is_allowed(123)
    assert await dm_cog.config.allowed_guilds() == [123]
    await click(await ask(dm_cog, "서버 123 음성 참여 범위를 채널 참여자로 바꿔줘"))
    assert await dm_cog.config.guild_from_id(123).audience() == "participants"
    assert await dm_cog.config.guild_from_id(456).audience() == "owner"
    await click(await ask(dm_cog, "서버 123 대화 차단해줘"))
    assert not dm_cog._is_allowed(123)
    assert await dm_cog.config.allowed_guilds() == []


def replace_lookup_command(monkeypatch, bot, command):
    original = bot.get_command
    monkeypatch.setattr(
        bot, "get_command", lambda name: command if name == "voicechat lookup" else original(name)
    )


async def test_dm_omits_unavailable_lookup_and_explains_why(dm_cog, monkeypatch):
    replace_lookup_command(monkeypatch, dm_cog.bot, None)
    monkeypatch.setitem(sys.modules, "redbot.cogs.voicechat.lookup", None)
    ctx = await ask(dm_cog, "설정 도움말")
    assert "웹 검색" not in ctx.send.await_args.args[0]
    ctx = await ask(dm_cog, "서버 123 웹 검색 켜줘")
    assert "정보 조회 기능을 사용할 수 없" in ctx.send.await_args.args[0]
    assert "view" not in ctx.send.await_args.kwargs


@pytest.fixture
def lookup(dm_cog, monkeypatch):
    if dm_cog.bot.get_command("voicechat lookup"):
        from redbot.cogs.voicechat import lookup

        return lookup

    # 선택 기능이 없는 설치에서는 설정 스냅샷과 단일 항목 갱신 계약만 재현한다.
    settings = {"web": False, "daily": 20, "provider": "openai"}

    async def read(cog, guild):
        return settings.copy()

    def validate(updated):
        if type(updated["daily"]) is not int or not 0 <= updated["daily"] <= 100:
            raise ValueError

    async def write(cog, guild, patch, *, expected):
        if settings != expected:
            raise ValueError
        validate({**settings, **patch})
        settings.update(patch)

    adapter = SimpleNamespace(read_lookup=read, validate_lookup=validate, write_lookup=write)
    monkeypatch.setitem(sys.modules, "redbot.cogs.voicechat.lookup", adapter)
    replace_lookup_command(monkeypatch, dm_cog.bot, dm_cog.voicechat)
    return adapter


async def test_dm_lookup_validates_and_writes_only_confirmed_patch(dm_cog, lookup, monkeypatch):
    guild = dm_cog.bot.get_guild(123)
    current = await lookup.read_lookup(dm_cog, guild)
    write = AsyncMock(wraps=lookup.write_lookup)
    monkeypatch.setattr(lookup, "write_lookup", write)
    ctx = await ask(dm_cog, "서버 123 일일 조회 한도를 101회로 바꿔줘")
    assert "조회 설정값" in ctx.send.await_args.args[0]
    assert "view" not in ctx.send.await_args.kwargs
    ctx = await ask(dm_cog, "서버 123 웹 검색 켜줘")
    assert "외부 검색" in ctx.send.await_args.args[0]
    write.assert_not_awaited()
    await click(ctx)
    write.assert_awaited_once_with(dm_cog, guild, {"web": True}, expected=current)
    assert (await lookup.read_lookup(dm_cog, guild))["web"] is True

    ctx = await ask(dm_cog, "서버 123 일일 조회 한도를 15회로 바꿔줘")
    snapshot = await lookup.read_lookup(dm_cog, guild)
    await lookup.write_lookup(dm_cog, guild, {"web": False}, expected=snapshot)
    write.reset_mock()
    await click(ctx)
    write.assert_not_awaited()
    assert "설정이 바뀌" in ctx.send.await_args.args[0]
    assert (await lookup.read_lookup(dm_cog, guild))["daily"] == snapshot["daily"]


async def test_dm_ai_opt_in_omits_scope_and_requires_separate_confirmation(dm_cog, monkeypatch):
    secrets = dm_cog.directory / "secrets"
    secrets.mkdir()
    (secrets / "openai.key").write_text("test-only", encoding="ascii")
    request = AsyncMock(
        return_value=json.dumps(model_response({"key": "embeds", "value": "off"})).encode()
    )
    monkeypatch.setattr(services, "_request", request)
    question = "이제부터 임베드 없이 응답해주면 좋겠어"
    ctx = await ask(dm_cog, "서버 123 " + question)
    assert "OpenAI" in ctx.send.await_args.args[0] and "비용" in ctx.send.await_args.args[0]
    await click(ctx, "취소")
    ctx = await ask(dm_cog, "서버 123 " + question)
    request.assert_not_awaited()
    assert dm_cog._budget.report()["totals"]["requests"] == 0
    await click(ctx, "AI로 해석")
    request.assert_awaited_once()
    assert json.loads(request.await_args.kwargs["json"]["input"]) == {"question": question}
    assert dm_cog._budget.report()["totals"]["requests"] == 1
    setting = dm_cog.bot._config.guild_from_id(123).embeds
    assert await setting() is None
    await click(ctx)
    assert await setting() is False
