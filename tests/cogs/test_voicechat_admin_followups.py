from dataclasses import replace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from .test_voicechat_admin_dm import ask, click, dm_cog, view
from .test_voicechat_admin_tools import auto_setting, greeting


@pytest.fixture
async def isolated_core_settings(dm_cog, monkeypatch):
    # VoiceChat 설정을 지워도 Red의 전역·서버 설정과 언어 캐시는 남는다.
    bot = dm_cog.bot
    config = bot._config
    server_embeds = config.guild_from_id(456).embeds
    global_before, server_before = await config.embeds(), await server_embeds()
    locale, prefixes = await config.locale(), await config.prefix()
    monkeypatch.setattr("redbot.core._i18n.set_global_locale", lambda locale: None)
    try:
        await config.embeds.set(True)
        await server_embeds.clear()
        await bot._i18n_cache.set_locale(None, "en-US")
        yield
    finally:
        await config.embeds.set(global_before)
        await server_embeds.set(server_before)
        await bot._i18n_cache.set_locale(None, locale)
        await bot.set_prefixes(prefixes)


def can_apply(ctx):
    menu = ctx.send.await_args.kwargs.get("view") if ctx.send.await_args else None
    return menu is not None and any(getattr(i, "label", None) == "적용" for i in menu.children)


async def test_unqualified_count_keeps_number_while_asking_period_then_server(dm_cog, greeting):
    ctx = await ask(dm_cog, "한도를 15회로 바꿔줘")
    assert {i.label for i in view(ctx).children} == {"일일 조회 횟수", "월 요청 횟수", "취소"}
    await ask(dm_cog, "일일")
    ctx = await ask(dm_cog, "서버 456으로 해줘")
    assert can_apply(ctx) and "456" in ctx.send.await_args.args[0]
    await click(ctx)
    assert (await dm_cog.config.guild_from_id(456).lookup())["daily"] == 15
    greeting.request.assert_not_awaited()


async def test_related_question_reuses_server_unless_replaced(dm_cog, greeting):
    await ask(dm_cog, "서버 456 검색 엔진 알려줘")
    ctx = await ask(dm_cog, "그럼 웹 검색도 켜줘")
    assert can_apply(ctx) and "456" in ctx.send.await_args.args[0]
    ctx = await ask(dm_cog, "그럼 서버 123은?")
    assert not can_apply(ctx) and "123" in ctx.send.await_args.args[0]
    assert "웹 검색" in ctx.send.await_args.args[0]
    greeting.request.assert_not_awaited()


async def test_pending_daily_limit_does_not_switch_to_monthly(dm_cog, greeting):
    await ask(dm_cog, "서버 456 일일 조회 한도 바꿔줘")
    ctx = await ask(dm_cog, "한도를 15회로 바꿔줘")
    assert can_apply(ctx) and "456" in ctx.send.await_args.args[0]
    await click(ctx)
    assert (await dm_cog.config.guild_from_id(456).lookup())["daily"] == 15
    greeting.request.assert_not_awaited()


async def test_ai_can_reuse_server_without_receiving_previous_dm(dm_cog, greeting, auto_setting):
    await click(await ask(dm_cog, "DM 자동 해석 켜줘"))
    await ask(dm_cog, "서버 456 검색 엔진 알려줘")
    greeting.propose("needs_value", "provider")
    await ask(dm_cog, "자료 찾을 때 다른 엔진을 쓰고 싶은데")
    ctx = await ask(dm_cog, "없는엔진")
    assert not can_apply(ctx) and "엔진" in ctx.send.await_args.args[0]
    ctx = await ask(dm_cog, "SearXNG")
    assert can_apply(ctx) and "456" in ctx.send.await_args.args[0]
    greeting.request.assert_awaited_once()
    assert "456" not in greeting.request.await_args.kwargs["json"]["input"]


async def test_custom_literal_tool_can_take_quoted_reply(dm_cog, greeting):
    greeting.propose("needs_value", "greeting")
    ctx = await ask(dm_cog, "환영 문구 바꿔줘")
    await click(ctx, "AI로 해석")
    ctx = await ask(dm_cog, "“반가워”")
    assert can_apply(ctx)
    greeting.tool.apply.assert_not_awaited()
    greeting.request.assert_awaited_once()


async def test_provider_change_keeps_only_the_server_just_read(dm_cog, greeting, auto_setting):
    await click(await ask(dm_cog, "DM 자동 해석 켜줘"))
    lookup = dm_cog.config.guild_from_id(456).lookup
    before = await lookup()
    await ask(dm_cog, "서버 456 검색 엔진 알려줘")
    ctx = await ask(dm_cog, "그럼 SearXNG로 바꿔줘")
    ctx.send.assert_awaited_once()
    assert "456" in ctx.send.await_args.args[0]
    assert "searxng" in ctx.send.await_args.args[0].lower()
    assert can_apply(ctx) and await lookup() == before
    await click(ctx)
    assert await lookup() == {**before, "provider": "searxng"}
    assert await dm_cog.config.guild_from_id(123).lookup() == before
    greeting.request.assert_not_awaited()


async def test_missing_value_and_scope_accept_separate_dm_replies(dm_cog, greeting, auto_setting):
    await click(await ask(dm_cog, "DM 자동 해석 켜줘"))
    lookup = dm_cog.config.guild_from_id(123).lookup
    async with lookup() as current:
        current["provider"] = "searxng"
    before = await lookup()
    value = await ask(dm_cog, "검색 엔진 바꿔줘")
    assert "SearXNG" in {item.label for item in view(value).children}
    scope = await ask(dm_cog, "GPT")
    select = next(i for i in view(scope).children if isinstance(i, discord.ui.Select))
    assert {option.value for option in select.options} == {"123", "456"}
    assert not can_apply(scope) and await lookup() == before
    ctx = await ask(dm_cog, "서버 123")
    assert "123" in ctx.send.await_args.args[0] and can_apply(ctx)
    assert view(value).is_finished() and view(scope).is_finished()
    assert await lookup() == before
    await click(ctx)
    assert await lookup() == {**before, "provider": "openai"}
    greeting.request.assert_not_awaited()
    assert dm_cog._budget.report()["totals"]["requests"] == 0


async def test_pending_server_choice_does_not_guess_between_matching_names(dm_cog, greeting):
    await ask(dm_cog, "검색 엔진을 SearXNG로 바꿔줘")
    scope = await ask(dm_cog, "별빛 서버")
    assert not can_apply(scope)
    ctx = await ask(dm_cog, "서버 456")
    assert can_apply(ctx) and "456" in ctx.send.await_args.args[0]
    await click(ctx)
    assert (await dm_cog.config.guild_from_id(123).lookup())["provider"] == "openai"
    assert (await dm_cog.config.guild_from_id(456).lookup())["provider"] == "searxng"
    greeting.request.assert_not_awaited()


async def test_text_scope_works_above_discord_select_limit(dm_cog, greeting, monkeypatch):
    for guild_id in range(1000, 1024):
        guild = MagicMock(spec=discord.Guild)
        guild.id, guild.name, guild.unavailable = guild_id, str(guild_id), False
        monkeypatch.setitem(dm_cog.bot._connection._guilds, guild_id, guild)
    scope = await ask(dm_cog, "검색 엔진을 SearXNG로 바꿔줘")
    assert {item.label for item in view(scope).children} == {"취소"}
    ctx = await ask(dm_cog, "서버 456")
    assert can_apply(ctx) and "456" in ctx.send.await_args.args[0]
    greeting.request.assert_not_awaited()


async def test_scope_reply_cannot_select_a_replaced_tool(dm_cog, greeting, monkeypatch):
    await ask(dm_cog, "검색 엔진을 SearXNG로 바꿔줘")
    tools = dm_cog._assistant.tools
    monkeypatch.setitem(tools, "provider", replace(tools["provider"], label="새 도구"))
    reply = await ask(dm_cog, "서버 123")
    assert not can_apply(reply)
    assert (await dm_cog.config.guild_from_id(123).lookup())["provider"] == "openai"
    greeting.request.assert_not_awaited()


@pytest.mark.usefixtures("isolated_core_settings")
async def test_option_button_then_typed_global_scope(dm_cog, greeting):
    ctx = await ask(dm_cog, "임베드 바꿔줘")
    assert {item.label for item in view(ctx).children} == {"켜기", "끄기", "취소"}
    await click(ctx, "끄기")
    assert not can_apply(ctx) and "검색" not in ctx.send.await_args.args[0]
    ctx = await ask(dm_cog, "전역")
    assert can_apply(ctx) and await dm_cog.bot._config.embeds() is True
    await click(ctx)
    assert await dm_cog.bot._config.embeds() is False
    assert await dm_cog.bot._config.guild_from_id(456).embeds() is None
    greeting.request.assert_not_awaited()


@pytest.mark.usefixtures("isolated_core_settings")
async def test_ai_can_ask_for_a_value_without_receiving_the_reply(dm_cog, greeting, auto_setting):
    await click(await ask(dm_cog, "DM 자동 해석 켜줘"))
    greeting.propose("needs_value", "prefix")
    current = await ask(dm_cog, "전역 명령을 시작하는 표식을 새로 정해줘")
    assert "접두사" in current.send.await_args.args[0] and not can_apply(current)
    greeting.request.assert_awaited_once()
    ctx = await ask(dm_cog, "“?”")
    assert can_apply(ctx) and await dm_cog.bot._config.prefix() == ["!"]
    await click(ctx)
    assert await dm_cog.bot._config.prefix() == ["?"]
    greeting.request.assert_awaited_once()


@pytest.mark.usefixtures("isolated_core_settings")
@pytest.mark.parametrize(
    "subject,reply,key,expected",
    [
        ("전역 언어", "한국어로 바꿔줘", "locale", "ko-KR"),
        ("전역 명령 접두사", "?로 바꿔줘", "prefix", ["?"]),
        ("서버 456 임베드", "그럼 꺼줘", "embeds", False),
        ("서버 456 하루 조회 한도", "17회로 바꿔줘", "daily", 17),
        ("서버 456 하루 조회 한도", "한도를 15회로 바꿔줘", "daily", 15),
        ("월 GPT 요청 한도", "1,250회로 바꿔줘", "limit", 1250),
        ("월 예산", "5.75달러로 바꿔줘", "usd", "5.75"),
        ("서버 456 음성 참여 범위", "채널 참여자로 바꿔줘", "audience", "participants"),
    ],
)
async def test_typed_followups_use_the_setting_and_scope_just_read(
    dm_cog, greeting, auto_setting, subject, reply, key, expected
):
    await click(await ask(dm_cog, "DM 자동 해석 켜줘"))

    async def saved():
        if key == "daily":
            return (await dm_cog.config.guild_from_id(456).lookup())["daily"]
        if key == "audience":
            return await dm_cog.config.guild_from_id(456).audience()
        if key == "limit":
            return dm_cog._budget.report()["limit"]
        if key == "usd":
            return dm_cog._budget.report()["dollar_limit"]
        config = dm_cog.bot._config
        group = config.guild_from_id(456) if key == "embeds" else config
        return await getattr(group, key)()

    before = await saved()
    current = await ask(dm_cog, subject + " 알려줘")
    assert not can_apply(current)
    ctx = await ask(dm_cog, reply)
    assert can_apply(ctx)
    if "456" in subject:
        assert "456" in ctx.send.await_args.args[0]
    assert await saved() == before
    await click(ctx)
    assert await saved() == expected
    greeting.request.assert_not_awaited()


async def test_nickname_followup_preserves_quoted_words_and_case(dm_cog, greeting):
    member = dm_cog.bot.get_guild(456).me
    member.nick, member.edit = "루비", AsyncMock()
    await ask(dm_cog, "서버 456 봇 별명 알려줘")
    ctx = await ask(dm_cog, "그럼 “네모 Blue”로 바꿔줘")
    assert "네모 Blue" in ctx.send.await_args.args[0] and can_apply(ctx)
    member.edit.assert_not_awaited()
    await click(ctx)
    member.edit.assert_awaited_once_with(nick="네모 Blue")
    greeting.request.assert_not_awaited()


@pytest.mark.parametrize("minutes_first", [True, False])
async def test_history_asks_for_the_missing_part_before_preview(
    dm_cog, greeting, auto_setting, minutes_first
):
    await click(await ask(dm_cog, "DM 자동 해석 켜줘"))
    setting = dm_cog.config.guild_from_id(456).text_history
    before = await setting()
    if minutes_first:
        partial = await ask(dm_cog, "서버 456 대화 기록을 12분으로 바꿔줘")
        missing, reply = "쌍", "5쌍"
    else:
        await ask(dm_cog, "서버 456 대화 기록 알려줘")
        partial = await ask(dm_cog, "5쌍으로 바꿔줘")
        missing, reply = "분", "12분"
    assert missing in partial.send.await_args.args[0] and not can_apply(partial)
    ctx = await ask(dm_cog, reply)
    assert all(s in ctx.send.await_args.args[0] for s in ("456", "12분", "5쌍"))
    assert can_apply(ctx) and await setting() == before
    await click(ctx)
    assert await setting() == {"minutes": 12, "pairs": 5}
    assert await dm_cog.config.guild_from_id(123).text_history() == before
    greeting.request.assert_not_awaited()


async def test_new_subject_and_server_override_pending_change(dm_cog, greeting):
    pending = await ask(dm_cog, "서버 456 검색 엔진 바꿔줘")
    ctx = await ask(dm_cog, "서버 123 하루 조회 한도를 19회로 바꿔줘")
    assert can_apply(ctx) and "123" in ctx.send.await_args.args[0]
    assert view(pending).is_finished()
    await click(ctx)
    first = await dm_cog.config.guild_from_id(123).lookup()
    second = await dm_cog.config.guild_from_id(456).lookup()
    assert first == {**second, "daily": 19}
    assert second["provider"] == "openai" and second["daily"] == 20
    greeting.request.assert_not_awaited()


@pytest.mark.parametrize("cause", ["expired", "another_owner", "erased", "command_disabled"])
async def test_short_reply_cannot_reuse_invalid_read_scope(dm_cog, greeting, monkeypatch, cause):
    user = 7
    if cause == "expired":
        monkeypatch.setattr("redbot.cogs.voicechat.owner_assistant._READ_TTL", 0)
    await ask(dm_cog, "서버 456 검색 엔진 알려줘")
    if cause == "another_owner":
        user = 8
        dm_cog.bot.owner_ids.add(user)
    elif cause == "erased":
        await dm_cog.red_delete_data_for_user(requester="user_strict", user_id=user)
    elif cause == "command_disabled":
        dm_cog.bot.get_command("voicechat lookup").disable_in(dm_cog.bot.get_guild(456))
    reply = await ask(dm_cog, "SearXNG로 바꿔줘", user=user)
    assert not can_apply(reply)
    assert (await dm_cog.config.guild_from_id(456).lookup())["provider"] == "openai"
    greeting.request.assert_not_awaited()


async def test_cancelled_scope_cannot_be_completed_with_a_late_dm(dm_cog, greeting):
    scope = await ask(dm_cog, "검색 엔진을 SearXNG로 바꿔줘")
    await click(scope, "취소")
    reply = await ask(dm_cog, "서버 123")
    assert not can_apply(reply)
    assert (await dm_cog.config.guild_from_id(123).lookup())["provider"] == "openai"
    greeting.request.assert_not_awaited()


async def test_sensitive_reply_to_literal_prompt_is_neither_echoed_nor_sent(
    dm_cog, greeting, auto_setting
):
    await click(await ask(dm_cog, "DM 자동 해석 켜줘"))
    await ask(dm_cog, "서버 456 봇 별명 바꿔줘")
    ctx = await ask(dm_cog, "“비밀번호는 비공개예시”로 바꿔줘")
    assert "비공개예시" not in ctx.send.await_args.args[0]
    assert "인증" in ctx.send.await_args.args[0] and not can_apply(ctx)
    greeting.request.assert_not_awaited()


async def test_question_about_provider_change_is_not_a_proposal(dm_cog, greeting):
    await ask(dm_cog, "서버 456 검색 엔진 알려줘")
    ctx = await ask(dm_cog, "그럼 SearXNG로 바꾸면 어디에 적용돼?")
    assert not can_apply(ctx) and "456" in ctx.send.await_args.args[0]
    assert (await dm_cog.config.guild_from_id(456).lookup())["provider"] == "openai"
    greeting.request.assert_not_awaited()


@pytest.mark.parametrize("append", [True, False])
async def test_character_text_requires_explicit_add_or_replace(dm_cog, greeting, append):
    path = dm_cog.directory / "character.md"
    before = path.read_text(encoding="utf-8")
    instruction = "낯선 사람에게도 친절하게 인사해."
    await ask(dm_cog, "성격 보여줘")
    ctx = await ask(dm_cog, f"“{instruction}”로 바꿔줘")
    assert {item.label for item in view(ctx).children} == {"지침 추가", "전체 교체", "취소"}
    if append:
        ctx = await ask(dm_cog, "추가해줘")
    else:
        await click(ctx, "전체 교체")
    assert can_apply(ctx) and instruction in ctx.send.await_args.args[0]
    assert path.read_text(encoding="utf-8") == before
    await click(ctx)
    after = path.read_text(encoding="utf-8")
    if append:
        assert after.startswith(before) and after.rstrip().endswith(instruction)
    else:
        assert after.strip() == instruction
    greeting.request.assert_not_awaited()


@pytest.mark.parametrize("unit", ["회", "달러"])
async def test_usage_followup_keeps_number_but_asks_which_unit(dm_cog, greeting, unit):
    before = dm_cog._budget.report()
    await ask(dm_cog, "이번 달 사용량 알려줘")
    ctx = await ask(dm_cog, "120으로 바꿔줘")
    assert {item.label for item in view(ctx).children} == {"월 요청 횟수", "월 달러 예산", "취소"}
    ctx = await ask(dm_cog, unit)
    assert can_apply(ctx) and "120" in ctx.send.await_args.args[0]
    assert dm_cog._budget.report()["limit"] == before["limit"]
    assert dm_cog._budget.report()["dollar_limit"] == before["dollar_limit"]
    await click(ctx)
    after = dm_cog._budget.report()
    assert after["limit"] == (120 if unit == "회" else before["limit"])
    assert after["dollar_limit"] == ("120" if unit == "달러" else before["dollar_limit"])
    greeting.request.assert_not_awaited()


@pytest.mark.parametrize(
    "subject,answer,key,value",
    [
        ("요약 모델 바꿔줘", "gpt-6.1-terra", "model", "gpt-6.1-terra"),
        ("요약 추론 수준 알려줘", "그럼 low로 낮춰줘", "effort", "low"),
        ("요약 모델 알려줘", "low로 낮춰줘", "effort", "low"),
    ],
)
async def test_summary_followups_do_not_change_chat_settings(
    dm_cog, greeting, subject, answer, key, value
):
    setting = dm_cog.config.guild_from_id(456).lookup
    before = await setting()
    await ask(dm_cog, f"서버 456 {subject}")
    ctx = await ask(dm_cog, answer)
    assert can_apply(ctx) and "456" in ctx.send.await_args.args[0]
    assert await setting() == before
    await click(ctx)
    assert await setting() == {**before, key: value}
    assert await dm_cog.config.guild_from_id(123).lookup() == before
    assert await dm_cog.config.chat_effort_override() is None
    greeting.request.assert_not_awaited()
