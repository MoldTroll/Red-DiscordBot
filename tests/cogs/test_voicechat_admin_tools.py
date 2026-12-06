import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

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
