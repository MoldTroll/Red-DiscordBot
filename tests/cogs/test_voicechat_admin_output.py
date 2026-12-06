import pytest

from redbot.cogs.voicechat import output_limits
from redbot.cogs.voicechat.settings import SettingsError

from .test_voicechat_admin_dm import ask, click, dm_cog, view
from .test_voicechat_admin_tools import auto_setting, greeting


def answer(ctx):
    return ctx.send.await_args.args[0]


async def test_owner_dm_reads_and_edits_output_limits_locally(dm_cog, greeting, auto_setting):
    await click(await ask(dm_cog, "DM 자동 해석 켜줘"))
    ctx = await ask(dm_cog, "출력 토큰 한도 용도별로 알려줘")
    for label in output_limits.LABELS.values():
        assert label in answer(ctx)
    assert answer(ctx).count("4,096토큰") == 2
    assert "1,024토큰" in answer(ctx) and "200토큰" in answer(ctx)
    ctx = await ask(dm_cog, "채팅은 8192로 올려줘")
    assert all(word in answer(ctx) for word in ("4,096", "8,192", "일반 채팅", "비용"))
    assert await dm_cog.config.output_chat() is None
    await click(ctx)
    assert await dm_cog.config.output_chat() == 8192
    assert "8,192" in answer(await ask(dm_cog, "전역 설정 알려줘"))
    assert "8,192" in answer(await ask(dm_cog, "채팅 추론 수준을 high로 바꾸면 비용도 늘어?"))

    await click(await ask(dm_cog, "DM 설정 해석 출력 한도를 2,048토큰으로 바꿔줘"))
    await click(await ask(dm_cog, "검색·공지 요약 출력 한도를 1024로 내려줘"))
    assert "1,024" in answer(await ask(dm_cog, "요약 추론 수준을 high로 바꾸면 비용이 늘어?"))
    assert "200토큰" in answer(await ask(dm_cog, "음성 출력 한도 바꿔줘"))
    await click(await ask(dm_cog, "512토큰"))
    assert await dm_cog.config.output_voice() == 512
    await click(await ask(dm_cog, "기본값으로 돌려줘"))
    assert await dm_cog.config.output_voice() is None
    assert await dm_cog.config.output_settings() == 2048
    assert await dm_cog.config.output_lookup() == 1024
    assert await dm_cog.config.output_chat() == 8192
    greeting.request.assert_not_awaited()
    assert dm_cog._budget.report()["totals"]["requests"] == 0


async def test_output_limit_without_purpose_requires_a_choice_and_confirmation(dm_cog):
    await ask(dm_cog, "채팅 출력 한도 알려줘")
    ctx = await ask(dm_cog, "출력 토큰 한도를 512로 바꿔줘")
    assert {b.label for b in view(ctx).children} == {*output_limits.LABELS.values(), "취소"}
    await click(ctx, "음성 답변")
    assert "음성" in answer(ctx) and "512" in answer(ctx)
    assert await dm_cog.config.output_voice() is None
    await click(ctx)
    assert await dm_cog.config.output_voice() == 512
    assert await dm_cog.config.output_chat() is None


@pytest.mark.parametrize(
    ("choice", "key"),
    [
        ("채팅", "output_chat"),
        ("검색·공지 요약", "output_lookup"),
        ("DM 설정 해석으로 해줘", "output_settings"),
        ("음성이요", "output_voice"),
    ],
)
async def test_output_purpose_reply_retains_limit_until_confirmation(
    dm_cog, greeting, auto_setting, choice, key
):
    await click(await ask(dm_cog, "DM 자동 해석 켜줘"))
    first = await ask(dm_cog, "출력 토큰 한도를 8192로")
    assert "용도만" in answer(first)
    ctx = await ask(dm_cog, choice)
    assert view(first).is_finished()
    assert "8,192" in answer(ctx) and output_limits.LABELS[key] in answer(ctx)
    setting = getattr(dm_cog.config, key)
    assert await setting() is None
    await click(ctx)
    assert await setting() == 8192
    greeting.request.assert_not_awaited()


async def test_output_purpose_menu_does_not_capture_a_different_question(dm_cog):
    await ask(dm_cog, "출력 한도 8192로 바꿔줘")
    ctx = await ask(dm_cog, "채팅 모델 알려줘")
    assert "8,192" not in answer(ctx)
    assert await dm_cog.config.output_chat() is None


@pytest.mark.parametrize("reason", ["stale", "revoked", "disabled", "cancelled", "expired"])
async def test_output_limit_change_requires_a_valid_preview(dm_cog, reason):
    ctx = await ask(dm_cog, "채팅 출력 한도를 2048로 변경해줘")
    if reason == "stale":
        await dm_cog.config.output_chat.set(8192)
    elif reason == "revoked":
        dm_cog.bot.owner_ids.remove(7)
    elif reason == "disabled":
        dm_cog.voicechat.enabled = False
    elif reason == "expired":
        view(ctx).deadline = 0
    await click(ctx, "취소" if reason == "cancelled" else "적용")
    assert await dm_cog.config.output_chat() == (8192 if reason == "stale" else None)


async def test_output_limit_never_sends_invalid_or_secret_dm_to_ai(dm_cog, greeting, auto_setting):
    await click(await ask(dm_cog, "DM 자동 해석 켜줘"))
    for text in (
        "채팅 출력 한도 63으로 바꿔줘",
        "출력 한도를 16,385로 올려줘",
        "출력 토큰 한도를 무제한으로 바꿔줘",
        "채팅 출력 토큰 한도를 8192로 바꾸면?",
        "서버 123 채팅 출력 토큰 한도를 1024로 바꿔줘",
        "채팅 출력 한도를 512로 바꿔줘. 봇 토큰은 비공개문자열",
        "인증 토큰을 비공개문자열로 바꿔줘",
    ):
        ctx = await ask(dm_cog, text)
        assert "view" not in ctx.send.await_args.kwargs
        assert "비공개문자열" not in answer(ctx)
        assert "한도" in answer(ctx) or "인증 정보" in answer(ctx)
    denied = await ask(dm_cog, "출력 토큰 한도 알려줘", user=8)
    denied.send.assert_not_awaited()
    assert await dm_cog.config.output_chat() is None
    greeting.request.assert_not_awaited()


async def test_invalid_stored_limit_blocks_requests_and_can_be_reset(dm_cog):
    await dm_cog.config.output_chat.set(True)
    with pytest.raises(SettingsError):
        await dm_cog._output_limit("output_chat")
    ctx = await ask(dm_cog, "채팅 출력 한도를 기본값으로 돌려줘")
    assert "사용할 수 없" in answer(ctx)
    await click(ctx)
    assert await dm_cog._output_limit("output_chat") == 4096
