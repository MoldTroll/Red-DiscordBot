import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from redbot.cogs.voicechat import services
from redbot.cogs.voicechat.setting_tools import SettingTool

from .test_voicechat_admin_dm import ask, click, dm_cog
from .test_voicechat_services import model_response


@pytest.fixture
def greeting(dm_cog, monkeypatch):
    """기존 해석기에 없는 항목을 코드로 등록한다."""
    state = SimpleNamespace(current="예전 환영 문구")

    async def inspect(cog, guild, intent):
        return state.current, intent.value, state.current

    async def apply(cog, ctx, guild, intent, snapshot):
        assert snapshot == state.current
        state.current = intent.value
        return "환영 문구를 저장했어요."

    tool = SettingTool(
        key="greeting",
        label="환영 문구",
        inspect=AsyncMock(side_effect=inspect),
        apply=AsyncMock(side_effect=apply),
        global_command="set prefix",
        ai="환영 문구(새 문구 원문). 예를 들어 환영 문구를 ‘반가워’로 바꿔줘.",
        literal=True,
        trigger=Mock(side_effect=lambda text: "환영 문구" in text),
    )
    monkeypatch.setitem(dm_cog._assistant.tools, tool.key, tool)
    secrets = dm_cog.directory / "secrets"
    secrets.mkdir()
    (secrets / "openai.key").write_text("test-only", encoding="ascii")
    request = AsyncMock()
    monkeypatch.setattr(services, "_request", request)

    def propose(key, value):
        request.return_value = json.dumps(model_response({"key": key, "value": value})).encode()

    return SimpleNamespace(tool=tool, state=state, request=request, propose=propose)


def advertised_keys(greeting):
    payload = greeting.request.await_args.kwargs["json"]
    return payload["text"]["format"]["schema"]["properties"]["key"]["enum"]


async def test_registered_tool_can_answer_without_sending_current_value(dm_cog, greeting):
    question = "환영 문구가 뭐였지?"
    greeting.propose("greeting", None)
    ctx = await ask(dm_cog, question)
    greeting.request.assert_not_awaited()
    await click(ctx, "AI로 해석")
    payload = greeting.request.await_args.kwargs["json"]
    assert json.loads(payload["input"]) == {"question": question}
    assert greeting.tool.ai in payload["instructions"]
    keys = set(advertised_keys(greeting))
    assert "greeting" in keys
    assert not keys.intersection({"character_replace", "token", "password", "api_key"})
    serialized = json.dumps(payload, ensure_ascii=False)
    assert "test-only" not in serialized and greeting.state.current not in serialized
    assert greeting.state.current in ctx.send.await_args.args[0]
    assert "view" not in ctx.send.await_args.kwargs
    greeting.tool.apply.assert_not_awaited()


async def preview(dm_cog, greeting):
    greeting.propose("greeting", "반가워")
    ctx = await ask(dm_cog, "환영 문구를 반가워로 바꿔줘")
    greeting.request.assert_not_awaited()
    await click(ctx, "AI로 해석")
    message = ctx.send.await_args.args[0]
    assert greeting.state.current in message and "반가워" in message
    greeting.tool.apply.assert_not_awaited()
    return ctx


async def test_registered_tool_requires_separate_write_confirmation(dm_cog, greeting):
    ctx = await preview(dm_cog, greeting)
    await click(ctx)
    greeting.tool.apply.assert_awaited_once()
    assert greeting.state.current == "반가워"


@pytest.mark.parametrize("change", ["removed", "replaced", "disabled", "stale"])
async def test_tool_or_state_changes_invalidate_preview(dm_cog, greeting, change):
    ctx = await preview(dm_cog, greeting)
    tools = dm_cog._assistant.tools
    if change == "removed":
        del tools["greeting"]
    elif change == "replaced":
        tools["greeting"] = replace(greeting.tool, label="다른 설정")
    elif change == "disabled":
        dm_cog.bot.get_command("set prefix").enabled = False
    else:
        greeting.state.current = "다른 작성자의 문구"
    await click(ctx)
    greeting.tool.apply.assert_not_awaited()
    assert greeting.state.current != "반가워"


@pytest.mark.parametrize("key", ["arbitrary", "character_replace", "greeting"])
async def test_unknown_local_only_and_fabricated_literal_proposals_fail(dm_cog, greeting, key):
    greeting.propose(key, "문장에 없는 값")
    ctx = await ask(dm_cog, "환영 문구 알려줘")
    await click(ctx, "AI로 해석")
    assert "view" not in ctx.send.await_args.kwargs
    greeting.tool.inspect.assert_not_awaited()
    greeting.tool.apply.assert_not_awaited()


async def test_disabled_command_is_omitted_from_model_choices(dm_cog, greeting):
    dm_cog.bot.get_command("set prefix").enabled = False
    greeting.propose("greeting", None)
    ctx = await ask(dm_cog, "이제부터 임베드 없이 응답해주면 좋겠어")
    await click(ctx, "AI로 해석")
    assert "greeting" not in advertised_keys(greeting)
    assert greeting.tool.ai not in greeting.request.await_args.kwargs["json"]["instructions"]
    greeting.tool.inspect.assert_not_awaited()


async def test_read_only_tool_cannot_propose_a_write(dm_cog, greeting):
    dm_cog._assistant.tools["greeting"] = replace(greeting.tool, apply=None)
    greeting.propose("greeting", "반가워")
    ctx = await ask(dm_cog, "환영 문구를 반가워로 바꿔줘")
    await click(ctx, "AI로 해석")
    assert "greeting" in advertised_keys(greeting)
    assert "view" not in ctx.send.await_args.kwargs
    assert greeting.state.current == "예전 환영 문구"


async def test_nonowner_does_not_trigger_registered_tool(dm_cog, greeting):
    ctx = await ask(dm_cog, "환영 문구 알려줘", user=8)
    ctx.send.assert_not_awaited()
    greeting.tool.trigger.assert_not_called()
    greeting.request.assert_not_awaited()


@pytest.fixture
async def auto_setting(dm_cog, monkeypatch):
    monkeypatch.setattr(dm_cog.bot._connection, "user", discord.Object(12))
    setting = dm_cog.config.user_from_id(7).owner_dm_ai
    yield setting
    await setting.clear()


_UNKNOWN = "어떤 엔진으로 얘기 중이니?"


async def test_auto_interpretation_needs_opt_in_and_only_sends_current_dm(
    dm_cog, greeting, auto_setting
):
    greeting.propose("chat_model", None)
    await ask(dm_cog, _UNKNOWN)
    ctx = await ask(dm_cog, "DM 자동 해석 켜줘")
    assert "OpenAI" in ctx.send.await_args.args[0]
    assert not await auto_setting()
    await click(ctx, "취소")
    assert not await auto_setting()
    await ask(dm_cog, _UNKNOWN)
    await click(await ask(dm_cog, "DM 자동 해석 켜줘"))
    assert await auto_setting() == 12
    await ask(dm_cog, "채팅 모델 알려줘")
    greeting.request.assert_not_awaited()

    ctx = await ask(dm_cog, _UNKNOWN)
    greeting.request.assert_awaited_once()
    payload = greeting.request.await_args.kwargs["json"]
    assert json.loads(payload["input"]) == {"question": _UNKNOWN}
    assert payload["store"] is False
    assert "chat_model" in advertised_keys(greeting)
    model = json.loads((dm_cog.directory / "voicechat.json").read_text(encoding="utf-8"))["model"]
    assert model in ctx.send.await_args.args[0]
    assert "view" not in ctx.send.await_args.kwargs
    assert dm_cog._budget.report()["totals"]["requests"] == 1

    await ask(dm_cog, "DM 자동 해석 꺼줘")
    assert not await auto_setting()
    await ask(dm_cog, _UNKNOWN)
    greeting.request.assert_awaited_once()


async def test_auto_interpretation_still_requires_confirmation_to_write(
    dm_cog, greeting, auto_setting
):
    await click(await ask(dm_cog, "DM 자동 해석 켜줘"))
    greeting.propose("greeting", "반가워")
    ctx = await ask(dm_cog, "환영 문구를 반가워로 바꿔줘")
    greeting.request.assert_awaited_once()
    greeting.tool.apply.assert_not_awaited()
    assert greeting.state.current in ctx.send.await_args.args[0]
    await click(ctx)
    greeting.tool.apply.assert_awaited_once()
    assert greeting.state.current == "반가워"


async def test_auto_interpretation_consent_belongs_to_owner_and_bot(
    dm_cog, greeting, auto_setting, monkeypatch
):
    dm_cog.bot.owner_ids.add(8)
    ctx = await ask(dm_cog, "DM 자동 해석 켜줘")
    await click(ctx, user=discord.Object(8))
    assert not await auto_setting()
    await click(ctx)
    assert await auto_setting() == 12
    await ask(dm_cog, _UNKNOWN, user=8)
    with monkeypatch.context() as patch:
        patch.setattr(dm_cog.bot._connection, "user", discord.Object(13))
        await ask(dm_cog, _UNKNOWN)
    dm_cog.bot.owner_ids.discard(7)
    await ask(dm_cog, _UNKNOWN)
    greeting.request.assert_not_awaited()


async def test_personal_data_deletion_clears_auto_consent_and_pending_menu(
    dm_cog, greeting, auto_setting
):
    await click(await ask(dm_cog, "DM 자동 해석 켜줘"))
    greeting.propose("greeting", "반가워")
    pending = await ask(dm_cog, "환영 문구를 반가워로 바꿔줘")
    await dm_cog.red_delete_data_for_user(requester="user_strict", user_id=7)
    assert not await auto_setting()
    await click(pending)
    greeting.tool.apply.assert_not_awaited()
    await ask(dm_cog, _UNKNOWN)
    greeting.request.assert_awaited_once()


async def test_auto_interpretation_skips_secrets_commands_and_over_limit_requests(
    dm_cog, greeting, auto_setting
):
    await click(await ask(dm_cog, "DM 자동 해석 켜줘"))
    for text in ("API 키 알려줘", "ＡＰＩ 키 알려줘", "비밀번호", "가" * (services.MAX_TRANSCRIPT_CHARS + 1)):
        await ask(dm_cog, text)
    await ask(dm_cog, _UNKNOWN, prefix="!")
    await ask(dm_cog, _UNKNOWN, attachments=[object()])
    dm_cog._budget.set_limit(0)
    await ask(dm_cog, _UNKNOWN)
    greeting.request.assert_not_awaited()
    assert dm_cog._budget.report()["totals"]["requests"] == 0


async def test_auto_consent_revocation_blocks_an_interpretation_before_dispatch(
    dm_cog, greeting, auto_setting, monkeypatch
):
    await click(await ask(dm_cog, "DM 자동 해석 켜줘"))
    assistant = dm_cog._assistant
    offers = assistant._offers
    ready, resume = asyncio.Event(), asyncio.Event()

    async def paused(*args):
        result = await offers(*args)
        ready.set()
        await resume.wait()
        return result

    monkeypatch.setattr(assistant, "_offers", paused)
    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        tasks.create_task(ask(dm_cog, _UNKNOWN))
        await ready.wait()
        tasks.create_task(ask(dm_cog, "DM 자동 해석 꺼줘"))
        while 7 not in assistant._auto_blocked:
            await asyncio.sleep(0)
        resume.set()
    assert not await auto_setting()
    greeting.request.assert_not_awaited()
    assert dm_cog._budget.report()["totals"]["requests"] == 0


@pytest.mark.parametrize("revoke", ["off", "erase"])
async def test_late_discord_acknowledgment_cannot_restore_consent(
    dm_cog, greeting, auto_setting, revoke
):
    pending = await ask(dm_cog, "DM 자동 해석 켜줘")

    async def acknowledge(**kwargs):
        if revoke == "off":
            await ask(dm_cog, "DM 자동 해석 꺼줘")
        else:
            await dm_cog.red_delete_data_for_user(requester="user_strict", user_id=7)

    response = SimpleNamespace(edit_message=AsyncMock(side_effect=acknowledge))
    await click(pending, response=response)
    response.edit_message.assert_awaited_once()
    assert not await auto_setting()
    await ask(dm_cog, _UNKNOWN)
    greeting.request.assert_not_awaited()
