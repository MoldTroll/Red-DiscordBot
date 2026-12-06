import pytest

from redbot.cogs.voicechat import reply_lengths
from redbot.cogs.voicechat.admin_intents import Intent, checked_reply_proposal, reply_length_intent
from redbot.cogs.voicechat.settings import SettingsError

from .test_voicechat_admin_dm import ask, click, dm_cog, view
from .test_voicechat_admin_tools import advertised_keys, auto_setting, greeting


def answer(ctx):
    return ctx.send.await_args.args[0]


async def test_active_engines_use_lengths_saved_in_owner_dm(dm_cog, greeting):
    from redbot.cogs.voicechat.settings import read_settings
    from redbot.cogs.voicechat.text import _load_character

    settings = read_settings(dm_cog.directory)
    for path in (settings.stt_token_file, settings.tts_token_file):
        path.write_text("test-only", encoding="ascii")
    voice = (await dm_cog._services(settings)).engine
    _, chat = _load_character(
        dm_cog.directory, dm_cog._http, dm_cog._budget, dm_cog._output_limit, dm_cog._reply_limit
    )
    for engine, name, key, value in (
        (chat, "채팅", "reply_chat", 800),
        (chat, "검색 요약", "reply_lookup", 1800),
        (voice, "음성", "reply_voice", 180),
    ):
        ctx = await ask(dm_cog, f"{name} 답변 길이를 {value}자로 바꿔줘")
        assert await engine.reply_limit(key) == reply_lengths.DEFAULTS[key]
        await click(ctx)
        assert await engine.reply_limit(key) == value
    greeting.request.assert_not_awaited()


@pytest.mark.parametrize(
    ("request_text", "key", "value"),
    [
        ("답변 길이 알려줘", "reply_lengths", None),
        ("앞으로 좀 더 길게 답해줘", "reply_lengths", None),
        ("앞으로 항상 짧게 말해줘", "reply_lengths", None),
        ("음성 답변은 최대 몇 자야?", "reply_voice", None),
        ("음성 채팅 답변 길이를 200자로 늘려줘", "reply_voice", "200"),
        ("검색 요약을 1,800글자로 설정해 줘", "reply_lookup", "1800"),
        ("일반 채팅 글자 수 제한을 600으로 줄여줘", "reply_chat", "600"),
        ("채팅 답변 길이를 600자로 바꾸면?", "explain", "reply_chat"),
        ("검색·공지 요약 길이를 기본값으로 되돌려줘", "reply_lookup", "default"),
    ],
)
def test_length_requests(request_text, key, value):
    assert reply_length_intent(request_text) == Intent(key, value)


@pytest.mark.parametrize(
    "text",
    [
        "채팅 출력 토큰 한도를 512로 바꿔줘",
        "월 요청 한도를 300회로 바꿔줘",
        "음성 답변 길이를 90자로 바꾸지 마",
        "음성 답변 180자?!",
        "채팅 답변을 10,20자로 해줘",
        "음성은 100자, 검색은 800자로",
        "성격을 '300자로 대답해줘'로 바꿔줘",
        "내 별명을 800자로 바꿔줘",
    ],
)
def test_unrelated_or_ambiguous_content_cannot_set_length(text):
    assert reply_length_intent(text, "reply_chat") is None


@pytest.mark.parametrize(
    "text",
    [
        "음성 답변이 지금 180자로 돼 있는지 확인해줘",
        "음성 답변을 180자로 바꾸지 마",
        "음성 길이를 180자 이상으로 해줘",
        "음성은 최소 180자로 해줘",
        "음성 답변이 180자를 초과하게 해줘",
        "음성 답변은 180자보다 길게 해줘",
        "음성은 120~180자로 해줘",
        "음성 답변 길이 중 180자라는 게 무슨 말인지 설명해 줘",
        "음성 답변 180자야?!",
    ],
)
def test_ai_cannot_use_a_number_without_a_requested_upper_limit(text):
    assert checked_reply_proposal(text, Intent("reply_voice", "180")).value is None


@pytest.mark.parametrize(
    "text",
    [
        "음성 답변이 180자를 초과하지 않도록 해줘",
        "음성으로 읽는 내용은 180자 안에서 끝내 줘",
        "음성으로 읽는 내용은 180자 안에 들어오면 좋겠어",
    ],
)
def test_ai_can_propose_a_clear_upper_limit(text):
    intent = Intent("reply_voice", "180")
    assert checked_reply_proposal(text, intent) == intent


async def test_dm_length_read_followup_confirm_and_reset_are_local(dm_cog, greeting, auto_setting):
    await click(await ask(dm_cog, "DM 자동 해석 켜줘"))
    ctx = await ask(dm_cog, "답변 길이 알려줘")
    assert all(text in answer(ctx) for text in ("1,900자", "160자", "1,400자", "최대 몇 자"))
    ctx = await ask(dm_cog, "채팅은 800자로")
    assert "800자" in answer(ctx) and "모든 서버" in answer(ctx)
    assert await dm_cog.config.reply_chat() is None
    await click(ctx)
    assert "몇 자" in answer(await ask(dm_cog, "검색 요약은 더 길게 해줘"))
    await click(await ask(dm_cog, "1800자로 늘려줘"))
    await click(await ask(dm_cog, "음성 답변을 180자로 해줘"))
    assert await dm_cog._reply_limit("reply_voice") == 180
    assert await dm_cog._reply_limit("reply_lookup") == 1800
    assert await dm_cog._reply_limit("reply_chat") == 800
    assert await dm_cog._output_limit("output_chat") == 4096
    await click(await ask(dm_cog, "검색 요약 길이를 기본값으로 돌려줘"))
    assert await dm_cog.config.reply_lookup() is None
    assert await dm_cog._reply_limit("reply_lookup") == 1400
    assert dm_cog._budget.report()["totals"]["requests"] == 0
    greeting.request.assert_not_awaited()


async def test_missing_purpose_requires_choice_and_confirmation(dm_cog):
    await ask(dm_cog, "채팅 출력 한도 알려줘")
    ctx = await ask(dm_cog, "답변 길이를 120자로 설정해줘")
    assert {b.label for b in view(ctx).children} == {*reply_lengths.LABELS.values(), "취소"}
    await click(ctx, "음성")
    assert await dm_cog.config.reply_voice() is None
    await click(ctx)
    assert await dm_cog.config.reply_voice() == 120
    assert await dm_cog.config.reply_chat() is None
    assert await dm_cog.config.output_chat() is None


async def test_filling_only_missing_parts_preserves_context_and_units(
    dm_cog, greeting, auto_setting
):
    await click(await ask(dm_cog, "DM 자동 해석 켜줘"))
    await ask(dm_cog, "답변 길이를 180자로")
    ctx = await ask(dm_cog, "음성")
    assert "180자" in answer(ctx) and await dm_cog.config.reply_voice() is None
    await click(ctx)
    await ask(dm_cog, "검색 요약 길이 알려줘")
    ctx = await ask(dm_cog, "더 길게")
    assert "검색·공지 요약" in answer(ctx) and "몇 자" in answer(ctx)
    await click(await ask(dm_cog, "그럼 답변은 1700자로"))
    await ask(dm_cog, "검색 요약 길이 알려줘")
    ctx = await ask(dm_cog, "한도를 100회로 바꿔줘")
    assert "view" not in ctx.send.await_args.kwargs
    await click(await ask(dm_cog, "요약 출력 토큰 한도를 1024로 바꿔줘"))
    assert await dm_cog.config.reply_voice() == 180
    assert await dm_cog.config.reply_lookup() == 1700
    assert await dm_cog.config.output_lookup() == 1024
    assert dm_cog._budget.report()["limit"] == 300
    greeting.request.assert_not_awaited()


async def test_oversize_secret_and_non_owner_requests_are_blocked(dm_cog, greeting, auto_setting):
    await click(await ask(dm_cog, "DM 자동 해석 켜줘"))
    for text in (
        "음성 답변 길이 201자로 바꿔줘",
        "검색 요약 길이 99자로 바꿔줘",
        "서버 456 채팅 답변을 500자로 해줘",
        "음성 답변 180자로 해줘 봇 토큰은 비밀문자열",
    ):
        ctx = await ask(dm_cog, text)
        assert "view" not in ctx.send.await_args.kwargs
        assert "비밀문자열" not in answer(ctx)
    ctx = await ask(dm_cog, "음성 답변 길이를 120자로 해줘", user=8)
    ctx.send.assert_not_awaited()
    assert await dm_cog.config.reply_voice() is None
    greeting.request.assert_not_awaited()


async def test_stale_preview_cannot_replace_new_value_and_invalid_length_resets(dm_cog):
    ctx = await ask(dm_cog, "음성 답변 길이를 120자로 해줘")
    await dm_cog.config.reply_voice.set(True)
    await click(ctx)
    with pytest.raises(SettingsError):
        await dm_cog._reply_limit("reply_voice")
    await click(await ask(dm_cog, "음성 답변 길이를 기본값으로 돌려줘"))
    assert await dm_cog._reply_limit("reply_voice") == 160


@pytest.mark.parametrize("auto", [False, True])
async def test_ai_can_propose_explicit_length_with_consent(dm_cog, greeting, auto_setting, auto):
    if auto:
        await click(await ask(dm_cog, "DM 자동 해석 켜줘"))
    greeting.propose("reply_chat", "800")
    ctx = await ask(dm_cog, "평소 채팅할 때 보내는 한 메시지가 길어도 800자를 넘기지 않게 해줘")
    if not auto:
        greeting.request.assert_not_awaited()
        await click(ctx, "AI로 해석")
    assert "reply_chat" in advertised_keys(greeting)
    assert await dm_cog.config.reply_chat() is None
    await click(ctx)
    assert await dm_cog.config.reply_chat() == 800
    greeting.request.assert_awaited_once()


async def test_ai_cannot_invent_a_length(dm_cog, greeting):
    greeting.propose("reply_voice", "90")
    ctx = await ask(dm_cog, "읽어 줄 때는 말이 너무 길어서 좀 줄여줘")
    await click(ctx, "AI로 해석")
    assert "몇 자" in answer(ctx)
    assert "view" not in ctx.send.await_args.kwargs
    await click(await ask(dm_cog, "120자"))
    assert await dm_cog.config.reply_voice() == 120
