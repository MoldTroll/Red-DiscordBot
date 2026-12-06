import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from redbot.cogs.voicechat import owner_assistant, services
from redbot.cogs.voicechat.setting_tools import SettingTool

from .test_voicechat_admin_dm import ask, click, dm_cog, set_dm_chat_model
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


@pytest.mark.parametrize("outcome", ["preview", "failure", "revoked"])
async def test_slow_ai_edits_progress_with_menu_or_error(dm_cog, greeting, monkeypatch, outcome):
    monkeypatch.setattr("redbot.cogs.voicechat.text.PROGRESS_DELAY", 0)
    greeting.propose("greeting", "반가워")
    ctx = await ask(dm_cog, "환영 문구를 반가워로 바꿔줘")
    appeared = asyncio.Event()
    posted = SimpleNamespace(edit=AsyncMock(), delete=AsyncMock())

    async def send(*args, **kwargs):
        appeared.set()
        return posted

    async def interpret(*args, **kwargs):
        await appeared.wait()
        if outcome == "revoked":
            dm_cog.bot.owner_ids.remove(7)
        if outcome == "failure":
            raise services.ServiceError("비공개 오류")
        return greeting.request.return_value

    ctx.send.side_effect = send
    greeting.request.side_effect = interpret
    async with asyncio.timeout(5):
        await click(ctx, "AI로 해석")
    assert ctx.send.await_count == 2  # 전송 동의 안내와 진행 표시
    assert ctx.send.await_args.args[0].startswith("-# 🔨")
    assert ctx.send.await_args.kwargs["suppress_embeds"]
    greeting.tool.apply.assert_not_awaited()
    if outcome == "revoked":
        posted.delete.assert_awaited_once()
        posted.edit.assert_not_awaited()
        return
    posted.delete.assert_not_awaited()
    final = posted.edit.await_args.kwargs
    assert final["allowed_mentions"].to_dict() == discord.AllowedMentions.none().to_dict()
    if outcome == "failure":
        assert "해석" in final["content"] and "비공개 오류" not in final["content"]
        assert "view" not in final
    else:
        assert "반가워" in final["content"]
        await click(ctx, menu=final["view"])
        assert greeting.state.current == "반가워"


async def test_registered_tool_can_answer_without_sending_current_value(
    dm_cog, greeting, monkeypatch
):
    reserve = Mock(wraps=dm_cog._budget.reserve)
    monkeypatch.setattr(dm_cog._budget, "reserve", reserve)
    await dm_cog.config.output_settings.set(384)
    question = "환영 문구가 뭐였지?"
    greeting.propose("greeting", None)
    ctx = await ask(dm_cog, question)
    greeting.request.assert_not_awaited()
    await click(ctx, "AI로 해석")
    payload = greeting.request.await_args.kwargs["json"]
    assert json.loads(payload["input"]) == {"question": question}
    assert payload["max_output_tokens"] == reserve.call_args.args[2] == 384
    assert greeting.tool.ai in payload["instructions"]
    keys = set(advertised_keys(greeting))
    assert "greeting" in keys
    assert not keys.intersection({"character_replace", "token", "password", "api_key"})
    serialized = json.dumps(payload, ensure_ascii=False)
    assert "test-only" not in serialized and greeting.state.current not in serialized
    assert greeting.state.current in ctx.send.await_args.args[0]
    assert "view" not in ctx.send.await_args.kwargs
    greeting.tool.apply.assert_not_awaited()


async def test_existing_voice_engine_reads_new_limit_and_reset(dm_cog, greeting, monkeypatch):
    from redbot.cogs.voicechat.settings import SettingsError, read_settings

    config = read_settings(dm_cog.directory)
    for path in (config.stt_token_file, config.tts_token_file):
        path.write_text("test-only", encoding="ascii")
    engine = (await dm_cog._services(config)).engine
    reserve = Mock(wraps=dm_cog._budget.reserve)
    monkeypatch.setattr(dm_cog._budget, "reserve", reserve)
    decision = model_response({"end": False, "reply": None})
    greeting.request.return_value = json.dumps(decision).encode()

    async def ask_voice():
        await engine.respond_voice(
            "성격", [services.Turn("화자", "지금", "레드야")], names=["레드"], followup=False
        )

    for value, expected in ((None, 200), (512, 512), (None, 200)):
        await dm_cog.config.output_voice.set(value)
        await ask_voice()
        payload = greeting.request.await_args.kwargs["json"]
        assert payload["max_output_tokens"] == reserve.call_args.args[2] == expected
    await dm_cog.config.output_voice.set(True)
    with pytest.raises(SettingsError):
        await ask_voice()
    assert greeting.request.await_count == reserve.call_count == 3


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
_AVAILABLE_MODELS = "쓸 수 있는 모델과 추론깊이 알려줘"
_SCOPE_QUESTION = "high로 바꾸면 다른 채널에도 모두 적용돼?"


def short_reply(ctx):
    ctx.send.assert_awaited_once()
    assert "view" not in ctx.send.await_args.kwargs
    text = ctx.send.await_args.args[0]
    assert len(text) < 400 and "서버 목록 보여줘" not in text
    return text


async def test_owner_can_lift_and_restore_request_limit_locally_when_blocked(
    dm_cog, greeting, auto_setting
):
    await click(await ask(dm_cog, "DM 자동 해석 켜줘"))
    ledger = dm_cog._budget
    ledger.set_limit(0)
    ledger.set_dollar_limit("5")
    request = "월 GPT 요청 한도를 무제한으로 설정해줘"
    blocked = await ask(dm_cog, _UNKNOWN)
    assert request in short_reply(blocked)
    ctx = await ask(dm_cog, request)
    preview = ctx.send.await_args.args[0]
    assert all(word in preview for word in ("default", "0회", "무제한", "비용"))
    assert ledger.report()["limit"] == 0
    await click(ctx)
    assert ledger.report()["limit"] is None
    assert "무제한" in short_reply(await ask(dm_cog, "월 GPT 요청 한도가 몇 회야?"))
    await click(await ask(dm_cog, "월 요청 한도를 300회로 바꿔줘"))
    assert ledger.report()["limit"] == 300
    assert ledger.report()["dollar_limit"] == "5"
    assert ledger.report()["totals"]["requests"] == 0
    greeting.request.assert_not_awaited()


@pytest.mark.parametrize("auto", [False, True])
async def test_gpt_can_propose_unlimited_requests_but_owner_must_confirm(
    dm_cog, greeting, auto_setting, auto
):
    if auto:
        await click(await ask(dm_cog, "DM 자동 해석 켜줘"))
    greeting.propose("limit", "off")
    ctx = await ask(dm_cog, "이제 매달 GPT를 몇 번 쓰든 횟수 때문에 막히지 않게 해줘")
    if not auto:
        greeting.request.assert_not_awaited()
        await click(ctx, "AI로 해석")
    assert "limit" in advertised_keys(greeting)
    assert "off" in dm_cog._assistant.tools["limit"].ai
    assert "무제한" in ctx.send.await_args.args[0]
    assert dm_cog._budget.report()["limit"] == 300
    await click(ctx)
    report = dm_cog._budget.report()
    assert report["limit"] is None and report["totals"]["requests"] == 1
    greeting.request.assert_awaited_once()


@pytest.mark.parametrize("auto", [False, True])
async def test_dm_scope_followup_after_effort_read_stays_local(
    dm_cog, greeting, auto_setting, auto
):
    set_dm_chat_model(dm_cog, "gpt-6.1-terra")
    if auto:
        await click(await ask(dm_cog, "DM 자동 해석 켜줘"))
    await ask(dm_cog, "추론 수준은 어느정도야")
    text = short_reply(await ask(dm_cog, _SCOPE_QUESTION))
    assert all(word in text for word in ("모든", "서버", "채널", "일반 채팅", "다른 봇", "음성", "요약"))
    assert await dm_cog.config.chat_effort_override() is None
    greeting.request.assert_not_awaited()
    assert dm_cog._budget.report()["totals"]["requests"] == 0


async def test_dm_scope_followup_tracks_the_last_read_and_rechecks_permissions(dm_cog, greeting):
    await ask(dm_cog, "채팅 모델 알려줘")
    await ask(dm_cog, "서버 456 요약 추론 수준 알려줘")
    setting = dm_cog.config.guild_from_id(456).lookup
    before = await setting()
    text = short_reply(await ask(dm_cog, _SCOPE_QUESTION))
    assert "456" in text and "요약" in text and "채널" in text
    assert await setting() == before
    dm_cog.bot.get_command("voicechat lookup").disable_in(dm_cog.bot.get_guild(456))
    text = short_reply(await ask(dm_cog, _SCOPE_QUESTION))
    assert "비활성" in text or "사용할 수 없" in text
    greeting.request.assert_not_awaited()


async def test_explicit_setting_impact_question_overrides_previous_scope(dm_cog, greeting):
    await ask(dm_cog, "서버 456 요약 모델 알려줘")
    ctx = await ask(dm_cog, "일반 채팅 추론 수준을 high로 바꾸면 비용도 늘어?")
    text = short_reply(ctx)
    assert "456" not in text and "비용" in text and "4,096" in text
    assert await dm_cog.config.chat_effort_override() is None
    greeting.request.assert_not_awaited()


@pytest.mark.parametrize("reason", ["another_owner", "expired", "forgotten"])
async def test_dm_scope_question_without_recent_context_explains_both_scopes(
    dm_cog, greeting, monkeypatch, reason
):
    if reason == "expired":
        monkeypatch.setattr(owner_assistant, "_READ_TTL", 0.01)
    await ask(dm_cog, "서버 456 요약 모델 알려줘")
    user = 7
    if reason == "another_owner":
        ctx = await ask(dm_cog, _SCOPE_QUESTION, user=8)
        ctx.send.assert_not_awaited()
        dm_cog.bot.owner_ids.add(8)
        user = 8
    elif reason == "expired":
        await asyncio.sleep(0.03)
    else:
        dm_cog._assistant.forget(user)
    text = short_reply(await ask(dm_cog, _SCOPE_QUESTION, user=user))
    assert "456" not in text and "채팅" in text and "요약" in text
    assert "어떤 설정" in short_reply(await ask(dm_cog, "그럼 음성도?", user=user))
    greeting.request.assert_not_awaited()


@pytest.mark.parametrize("key", [None, "chat_model"])
async def test_ai_explains_a_setting_without_sending_recent_context(
    dm_cog, greeting, auto_setting, key
):
    await click(await ask(dm_cog, "DM 자동 해석 켜줘"))
    previous = "너 지금 채팅 대화 모델, 생각 깊이까지 알고싶어"
    if key is None:
        await ask(dm_cog, previous)
    greeting.propose("explain", key)
    question = "그거 여파가 어디까지야?" if key is None else "대화 엔진 쪽 여파가 궁금해"
    text = short_reply(await ask(dm_cog, question))
    assert "일반 채팅" in text and "채널" in text
    greeting.request.assert_awaited_once()
    payload = greeting.request.await_args.kwargs["json"]
    assert "explain" in advertised_keys(greeting)
    assert json.loads(payload["input"]) == {"question": question}
    assert previous not in json.dumps(payload, ensure_ascii=False)
    assert await dm_cog.config.chat_effort_override() is None


async def test_ambiguous_ai_result_is_brief_but_explicit_help_lists_commands(
    dm_cog, greeting, auto_setting
):
    await click(await ask(dm_cog, "DM 자동 해석 켜줘"))
    greeting.propose("unclear", None)
    assert "어떤 설정" in short_reply(await ask(dm_cog, _UNKNOWN))
    ctx = await ask(dm_cog, "설정 도움말")
    assert "서버 목록 보여줘" in ctx.send.await_args.args[0]
    greeting.request.assert_awaited_once()


async def test_search_engine_dm_asks_only_for_missing_choices(dm_cog, greeting, auto_setting):
    await click(await ask(dm_cog, "DM 자동 해석 켜줘"))
    setting = dm_cog.config.guild_from_id(456).lookup
    before = await setting()
    ctx = await ask(dm_cog, "검색 엔진 바꿔줘")
    menu = ctx.send.await_args.kwargs["view"]
    assert {item.label for item in menu.children} == {"OpenAI (GPT)", "SearXNG", "취소"}
    await click(ctx, "SearXNG")
    await click(ctx, 456)
    assert await setting() == before
    await click(ctx)
    assert await setting() == {**before, "provider": "searxng"}

    ctx = await ask(dm_cog, "검색 엔진을 gpt로 바꿔줘")
    assert "OpenAI" in ctx.send.await_args.args[0]
    await click(ctx, 456)
    text = ctx.send.await_args.args[0]
    assert all(word in text for word in ("openai", "searxng", "비용", "꺼져"))
    assert (await setting())["provider"] == "searxng"
    await click(ctx)
    assert await setting() == before
    greeting.request.assert_not_awaited()


@pytest.mark.parametrize(
    ("key", "value"),
    [("needs_value", "provider"), ("provider", "unsupported"), ("provider", "openai")],
)
async def test_ai_can_ask_for_a_missing_engine_without_guessing_scope(
    dm_cog, greeting, auto_setting, key, value
):
    await click(await ask(dm_cog, "DM 자동 해석 켜줘"))
    greeting.propose(key, value)
    question = "자료 찾을 때 다른 엔진을 쓰고 싶은데"
    ctx = await ask(dm_cog, "서버 123 " + question)
    payload = greeting.request.await_args.kwargs["json"]
    assert json.loads(payload["input"]) == {"question": question}
    assert "needs_value" in advertised_keys(greeting)
    await click(ctx, "SearXNG")
    assert "123" in ctx.send.await_args.args[0]
    setting = dm_cog.config.guild_from_id(123).lookup
    assert (await setting())["provider"] == "openai"
    await click(ctx)
    assert (await setting())["provider"] == "searxng"
    greeting.request.assert_awaited_once()


async def test_ai_asks_for_missing_custom_tool_value(dm_cog, greeting):
    greeting.propose("needs_value", "greeting")
    ctx = await ask(dm_cog, "환영 문구 바꿔줘")
    await click(ctx, "AI로 해석")
    assert "환영 문구" in ctx.send.await_args.args[0]
    assert "새 값" in ctx.send.await_args.args[0]
    greeting.tool.apply.assert_not_awaited()


async def test_ai_cannot_turn_a_hypothetical_request_into_a_write(dm_cog, greeting, auto_setting):
    await click(await ask(dm_cog, "DM 자동 해석 켜줘"))
    greeting.propose("greeting", "반가워")
    short_reply(await ask(dm_cog, "환영 문구가 반가워라고 뜬다면 괜찮을까?"))
    greeting.request.assert_awaited_once()
    greeting.tool.apply.assert_not_awaited()
    assert greeting.state.current == "예전 환영 문구"


async def test_dm_explanation_keeps_pending_change_unapplied(dm_cog):
    set_dm_chat_model(dm_cog, "gpt-6.1-terra")
    pending = await ask(dm_cog, "채팅 추론 수준을 high로 바꿔줘")
    for question in ("다른 서버에 적용돼?", "그럼 음성도?", "비용 더 들어?"):
        assert "일반 채팅" in short_reply(await ask(dm_cog, question))
        assert await dm_cog.config.chat_effort_override() is None
    await click(pending)
    assert (await dm_cog.config.chat_effort_override())["effort"] == "high"


async def test_dm_available_models_lists_only_live_known_models_without_generation(
    dm_cog, greeting, auto_setting
):
    await click(await ask(dm_cog, "DM 자동 해석 켜줘"))
    await ask(dm_cog, "서버 123 요약 모델 알려줘")
    ids = ("gpt-6.1-terra", "gpt-6.2-sol", "ft:private-project", "gpt-999-private")
    greeting.request.return_value = json.dumps(
        {"object": "list", "data": [{"id": model, "owned_by": "private-owner"} for model in ids]}
    ).encode()
    ctx = await ask(dm_cog, _AVAILABLE_MODELS)
    greeting.request.assert_awaited_once()
    args, kwargs = greeting.request.await_args
    assert args[1] == "GET" and str(args[2]) == "https://api.openai.com/v1/models"
    assert not {"json", "data", "params"}.intersection(kwargs)
    assert dm_cog._budget.report()["totals"]["requests"] == 0
    response = "\n".join(call.args[0] for call in ctx.send.await_args_list)
    assert all(model in response for model in ids[:2])
    assert all(level in response for level in ("none", "low", "medium", "high", "xhigh", "max"))
    for hidden in (*ids[2:], "gpt-6.2-astra", "private-owner", "test-only"):
        assert hidden not in response
    assert "view" not in ctx.send.await_args.kwargs


async def test_dm_available_models_updates_progress_without_generation(
    dm_cog, greeting, monkeypatch
):
    monkeypatch.setattr("redbot.cogs.voicechat.text.PROGRESS_DELAY", 0)
    greeting.request.return_value = b'{"object":"list","data":[{"id":"gpt-6.1-terra"}]}'
    ctx = await ask(dm_cog, _AVAILABLE_MODELS)
    ctx.send.assert_awaited_once()
    assert ctx.send.await_args.args[0].startswith("-# 🔍")
    assert "gpt-6.1-terra" in ctx.send.return_value.edit.await_args.kwargs["content"]
    assert dm_cog._budget.report()["totals"]["requests"] == 0


async def test_dm_available_models_checks_owner_and_command_before_request(dm_cog, greeting):
    ctx = await ask(dm_cog, _AVAILABLE_MODELS, user=8)
    ctx.send.assert_not_awaited()
    tool = dm_cog._assistant.tools["available_models"]
    assert tool.apply is None
    dm_cog.bot.get_command(tool.global_command).enabled = False
    await ask(dm_cog, _AVAILABLE_MODELS)
    greeting.request.assert_not_awaited()


async def test_dm_available_models_rechecks_owner_after_request(dm_cog, greeting):
    async def revoke(*args, **kwargs):
        dm_cog.bot.owner_ids.remove(7)
        return b'{"object":"list","data":[{"id":"gpt-6.1-terra"}]}'

    greeting.request.side_effect = revoke
    ctx = await ask(dm_cog, _AVAILABLE_MODELS)
    greeting.request.assert_awaited_once()
    ctx.send.assert_not_awaited()


async def test_dm_available_models_failure_does_not_reveal_credentials(dm_cog, greeting):
    greeting.request.side_effect = services.ServiceError("private-owner: test-only")
    ctx = await ask(dm_cog, _AVAILABLE_MODELS)
    greeting.request.assert_awaited_once()
    response = ctx.send.await_args.args[0]
    assert "모델" in response
    assert "private-owner" not in response and "test-only" not in response
    assert dm_cog._budget.report()["totals"]["requests"] == 0


async def test_dm_chat_model_effort_and_global_status_stay_local(dm_cog, greeting, auto_setting):
    model = "gpt-6.1-terra"
    set_dm_chat_model(dm_cog, model)
    await click(await ask(dm_cog, "DM 자동 해석 켜줘"))
    assert await auto_setting()
    for question in (
        "너 지금 채팅 대화 모델 알고싶어",
        "생각 깊이는 어느정도야",
        "전역설정 보고싶은데",
        "너 지금 채팅 대화 모델, 생각 깊이까지 알고싶어",
        "추론 수준은 어느정도야",
    ):
        ctx = await ask(dm_cog, question)
        ctx.send.assert_awaited_once()
        response = ctx.send.await_args.args[0]
        assert model in response and "추론 수준" in response and "기본" in response
        assert "(medium)" in response and "view" not in ctx.send.await_args.kwargs
        if question == "전역설정 보고싶은데":
            assert "접두사" in response
    greeting.request.assert_not_awaited()
    assert dm_cog._budget.report()["totals"]["requests"] == 0


async def test_dm_chat_effort_write_cannot_be_reinterpreted_as_summary_write(
    dm_cog, greeting, auto_setting
):
    set_dm_chat_model(dm_cog, "gpt-6.1-terra")
    await click(await ask(dm_cog, "DM 자동 해석 켜줘"))
    await ask(dm_cog, "서버 123 요약 모델 알려줘")
    greeting.propose("effort", "low")
    ctx = await ask(dm_cog, "일반 채팅 추론 수준을 낮게 설정해줘")
    assert "일반 채팅" in ctx.send.await_args.args[0]
    await click(ctx)
    assert await dm_cog.config.chat_effort_override() == {
        "model": "gpt-6.1-terra",
        "effort": "low",
    }
    ctx = await ask(dm_cog, "서버 123 요약 추론 수준 알려줘")
    assert "high" in ctx.send.await_args.args[0]
    greeting.request.assert_not_awaited()


async def test_dm_ai_chat_effort_requires_explicit_scope_and_current_consent(
    dm_cog, greeting, auto_setting
):
    set_dm_chat_model(dm_cog, "gpt-6.1-terra")
    await click(await ask(dm_cog, "DM 자동 해석 켜줘"))
    greeting.propose("chat_effort", "high")
    ctx = await ask(dm_cog, "일반 채팅 모델을 gpt-6.2-sol로 바꿔줘")
    assert "view" not in ctx.send.await_args.kwargs
    greeting.request.assert_not_awaited()

    await ask(dm_cog, "일반 채팅 모델 알려줘")
    ctx = await ask(dm_cog, "생각 깊이가 더 높았으면 좋겠어")
    assert "chat_effort" not in advertised_keys(greeting)
    assert "view" not in ctx.send.await_args.kwargs

    pending = await ask(dm_cog, "채팅의 추론 수준이 높았으면 좋겠어")
    assert "chat_effort" in advertised_keys(greeting)
    assert "effort" not in advertised_keys(greeting)
    assert await dm_cog.config.chat_effort_override() is None
    await ask(dm_cog, "DM 자동 해석 꺼줘")
    await click(pending)
    assert await dm_cog.config.chat_effort_override() is None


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


async def test_owner_dm_replay_charges_and_replies_only_once(dm_cog, greeting, auto_setting):
    greeting.propose("chat_model", None)
    await click(await ask(dm_cog, "DM 자동 해석 켜줘"))
    requests = await asyncio.gather(*(ask(dm_cog, _UNKNOWN, message_id=999999) for _ in range(2)))
    assert sum(bool(ctx.send.await_count) for ctx in requests) == 1
    await dm_cog.on_disconnect()
    replay = await ask(dm_cog, _UNKNOWN, message_id=999999)
    replay.send.assert_not_awaited()
    greeting.request.assert_awaited_once()
    assert dm_cog._budget.report()["totals"]["requests"] == 1

    again = await ask(dm_cog, _UNKNOWN)
    again.send.assert_awaited()
    assert greeting.request.await_count == 2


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
