import pytest

from .test_voicechat_admin_dm import ask, click, dm_cog, set_dm_chat_model, view
from .test_voicechat_admin_tools import auto_setting, greeting


MODEL = "gpt-6.1-terra"


def labels(ctx):
    return {item.label for item in view(ctx).children}


@pytest.mark.parametrize("auto,typed", [(False, False), (True, True)])
async def test_model_read_then_colloquial_effort_change_is_local(
    dm_cog, greeting, auto_setting, auto, typed
):
    set_dm_chat_model(dm_cog, MODEL)
    if auto:
        await click(await ask(dm_cog, "DM 자동 해석 켜줘"))
    current = await ask(dm_cog, "현재 사용중인 모델은?")
    assert MODEL in current.send.await_args.args[0]
    assert "medium" in current.send.await_args.args[0]
    setting = dm_cog.config.chat_effort_override
    for request in ("high로 올리자", "일반 채팅 모델 : high로 추론 수준 올려"):
        ctx = await ask(dm_cog, request)
        ctx.send.assert_awaited_once()
        assert labels(ctx) == {"적용", "취소"}
        assert "high" in ctx.send.await_args.args[0] and MODEL in ctx.send.await_args.args[0]
        assert await setting() is None
    previous = ctx
    higher = {"high", "xhigh", "max", "취소"}
    for question, expected in (
        ("채팅 모델 추론 수준 올리자고", higher),
        ("채팅모델 추론 수준 셋팅해줘", higher | {"none", "low", "medium", "기본값"}),
        ("채팅 모델 추론 수준 올려", higher),
    ):
        ctx = await ask(dm_cog, question)
        ctx.send.assert_awaited_once()
        assert labels(ctx) == expected
        assert await setting() is None
    await click(previous)
    assert await setting() is None
    if typed:
        ctx = await ask(dm_cog, "high")
    else:
        await click(ctx, "high")
    assert labels(ctx) == {"적용", "취소"}
    assert "high" in ctx.send.await_args.args[0]
    assert await setting() is None
    await click(ctx)
    assert await setting() == {"model": MODEL, "effort": "high"}
    greeting.request.assert_not_awaited()
    assert dm_cog._budget.report()["totals"]["requests"] == 0


async def test_effort_choice_checks_owner_and_current_model(dm_cog, greeting):
    set_dm_chat_model(dm_cog, MODEL)
    ctx = await ask(dm_cog, "채팅 모델 추론 수준 올려")
    denied = await ask(dm_cog, "high로 올리자", user=8)
    denied.send.assert_not_awaited()
    await click(ctx, "high", user=denied.author)
    assert "적용" not in labels(ctx)
    set_dm_chat_model(dm_cog, "gpt-4.1-mini")
    await click(ctx, "high")
    assert "view" not in ctx.send.await_args.kwargs
    assert await dm_cog.config.chat_effort_override() is None
    greeting.request.assert_not_awaited()


@pytest.mark.parametrize("cause", ["another_owner", "expired", "summary"])
async def test_effort_change_needs_recent_chat_scope(dm_cog, greeting, monkeypatch, cause):
    set_dm_chat_model(dm_cog, MODEL)
    user = 7
    if cause == "another_owner":
        user = 8
        dm_cog.bot.owner_ids.add(user)
    elif cause == "expired":
        monkeypatch.setattr("redbot.cogs.voicechat.owner_assistant._READ_TTL", 0)
    await ask(dm_cog, "채팅 모델 알려줘")
    if cause == "summary":
        await ask(dm_cog, "서버 456 요약 모델 알려줘")
    ctx = await ask(dm_cog, "high로 올리자", user=user)
    ctx.send.assert_awaited_once()
    if cause == "summary":
        assert "456" in ctx.send.await_args.args[0] and "요약" in ctx.send.await_args.args[0]
    else:
        assert "채팅" in ctx.send.await_args.args[0] and "요약" in ctx.send.await_args.args[0]
        assert "view" not in ctx.send.await_args.kwargs
    assert await dm_cog.config.chat_effort_override() is None
    greeting.request.assert_not_awaited()


@pytest.mark.parametrize(
    "model,level,direction,hint,choices",
    [
        (MODEL, "max", "올려", "가장 높은", set()),
        (MODEL, "none", "내려", "가장 낮은", set()),
        (MODEL, "high", "내려", "내릴까요", {"none", "low", "medium"}),
        ("gpt-4.1-mini", None, "올려", "기본값만", set()),
        ("gpt-6.2-sol", None, "올려", "확인할 수 없어", {"low", "medium", "high", "xhigh", "max"}),
    ],
)
async def test_directional_choices_follow_current_model_and_level(
    dm_cog, greeting, model, level, direction, hint, choices
):
    set_dm_chat_model(dm_cog, model)
    setting = dm_cog.config.chat_effort_override
    before = {"model": model, "effort": level} if level else None
    await setting.set(before)
    ctx = await ask(dm_cog, f"채팅 모델 추론 수준 {direction}")
    assert hint in ctx.send.await_args.args[0]
    if choices:
        assert labels(ctx) == choices | {"취소"}
    else:
        assert "view" not in ctx.send.await_args.kwargs
    assert await setting() == before
    greeting.request.assert_not_awaited()
