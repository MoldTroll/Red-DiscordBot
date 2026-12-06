import asyncio
import io
import json
import socket
import sqlite3
import threading
import wave
from contextlib import asynccontextmanager, contextmanager
from unittest.mock import AsyncMock, Mock

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer
import pytest

from redbot.cogs import voicechat
from redbot.cogs.voicechat import services
from redbot.cogs.voicechat.admin_intents import Intent
from redbot.cogs.voicechat.setting_tools import TOOLS
from redbot.cogs.voicechat.budget import BudgetError, BudgetLedger
from redbot.cogs.voicechat.services import CharacterEngine, Reply, ServiceError, Turn, WorkerClient
from redbot.core import data_manager


@asynccontextmanager
async def local_service(handler):
    app = web.Application()
    app.router.add_route("*", "/{path:.*}", handler)
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        yield server.make_url("/"), session


async def test_authenticated_workers_exchange_pcm16_in_memory(monkeypatch):
    pcm = b"\x01\x00\xff\xff" * 80
    reply = Reply("반가워!", "happy")
    captured = []
    audio = b""

    async def handler(request):
        nonlocal audio
        captured.append((request.method, request.path, request.headers["Authorization"]))
        if request.path.endswith("/health"):
            return web.json_response({"status": "ok", "transcription": "redvoice-v2"})
        if request.path.endswith("/v2/transcribe"):
            assert request.content_type == "application/vnd.redvoice.wav-v2"
            assert request.headers.getall("X-RedVoice-Record") == ["0"]
            audio = await request.read()
            with wave.open(io.BytesIO(audio)) as reader:
                assert reader.getparams()[:4] == (1, 2, 16_000, len(pcm) // 2)
                assert reader.readframes(reader.getnframes()) == pcm
            return web.json_response({"text": " 안녕 "})
        assert request.content_type == "application/json"
        assert await request.json() == {"text": reply.text, "tone": reply.tone}
        return web.Response(body=audio, content_type="audio/wav")

    async with local_service(handler) as (url, session):
        http = Mock(wraps=session.request)
        monkeypatch.setattr(session, "request", http)
        stt = WorkerClient(session, str(url / "stt"), "stt-secret")
        tts = WorkerClient(session, str(url / "tts"), "tts-secret")
        await stt.stt_health()
        await tts.health()
        assert await stt.transcribe(pcm) == "안녕"
        assert await tts.synthesize(reply) == audio
        assert [call.kwargs["timeout"].total for call in http.call_args_list] == [5, 5, 5, 30, 75]
    assert captured == [
        ("GET", "/stt/health", "Bearer stt-secret"),
        ("GET", "/tts/health", "Bearer tts-secret"),
        ("GET", "/stt/health", "Bearer stt-secret"),
        ("POST", "/stt/v2/transcribe", "Bearer stt-secret"),
        ("POST", "/tts/synthesize", "Bearer tts-secret"),
    ]


async def test_stt_refuses_legacy_worker_even_after_successful_start():
    requests = []

    async def handler(request):
        requests.append((request.path, await request.read()))
        if len(requests) == 1:
            return web.json_response({"status": "ok", "transcription": "redvoice-v2"})
        return web.json_response({"status": "ok"})

    async with local_service(handler) as (url, session):
        stt = WorkerClient(session, str(url), "test")
        await stt.stt_health()
        with pytest.raises(ServiceError):
            await stt.transcribe(b"\x01\x00", record_transcript=True)
    assert requests == [("/health", b""), ("/health", b"")]


async def test_stt_does_not_fall_back_if_worker_changes_after_health():
    paths = []

    async def handler(request):
        paths.append(request.path)
        if request.path == "/health":
            return web.json_response({"status": "ok", "transcription": "redvoice-v2"})
        assert request.content_type != "audio/wav"
        raise web.HTTPNotFound

    async with local_service(handler) as (url, session):
        stt = WorkerClient(session, str(url), "test")
        with pytest.raises(ServiceError, match="HTTP 404"):
            await stt.transcribe(b"\x01\x00")
    assert paths == ["/health", "/v2/transcribe"]


async def test_stt_checks_consent_after_connection_acquisition_before_audio():
    connected = False
    received = []
    trace = aiohttp.TraceConfig()

    async def before_headers(session, ctx, params):
        nonlocal connected
        if params.method == "POST":
            connected = True

    async def check():
        if connected:
            raise ServiceError("Consent expired.")

    async def handler(request):
        if request.path == "/health":
            return web.json_response({"status": "ok", "transcription": "redvoice-v2"})
        received.append(await request.read())
        return web.json_response({"text": ""})

    trace.on_request_headers_sent.append(before_headers)
    async with local_service(handler) as (url, _):
        async with aiohttp.ClientSession(trace_configs=[trace]) as session:
            stt = WorkerClient(session, str(url), "test")
            with pytest.raises(ServiceError):
                await stt.transcribe(b"\x01\x00", check_consent=check)
    assert connected
    assert not any(received)


async def test_stt_records_only_explicitly_opted_in_requests():
    from tools.voice_services.service_stt import Config, create_app

    recording = Mock()
    app = create_app(Config(token="test"), lambda _: "예시", recording=recording)
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        stt = WorkerClient(session, str(server.make_url("/")), "test")
        await stt.transcribe(b"\x01\x00", record_transcript=True)
        await stt.transcribe(b"\x01\x00")
        with pytest.raises(ServiceError):
            await stt.transcribe(b"\x01\x00", record_transcript="false")
    recording.record.assert_called_once_with(recording.ticket.return_value, 0.0625, "예시")


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("stage", ["untraced", "connected", "headers", "allowed"])
async def test_tts_requires_current_permission_when_sending_headers_and_body(stream, stage):
    checks = []
    received = []
    allowed = True
    wav = services._wav(bytes(640))
    reply = Reply("예시", "neutral")

    async def can_send():
        checks.append(allowed)
        return allowed

    async def revoke(*args):
        nonlocal allowed
        allowed = False

    async def handler(request):
        received.append(await request.json())
        return web.Response(body=wav, content_type="audio/wav")

    async def synthesize(tts):
        if stream:
            async with tts.synthesize_stream(reply, can_send=can_send) as result:
                return result
        return await tts.synthesize(reply, can_send=can_send)

    trace = services.request_trace_config()
    if stage == "connected":
        trace.on_connection_create_end.append(revoke)
    elif stage == "headers":
        trace.on_request_headers_sent.append(revoke)
    traces = [] if stage == "untraced" else [trace]
    async with local_service(handler) as (url, _):
        async with aiohttp.ClientSession(trace_configs=traces) as session:
            tts = WorkerClient(session, str(url), "test")
            if stage == "allowed":
                assert await synthesize(tts) == wav
            else:
                with pytest.raises(ServiceError):
                    await synthesize(tts)
    assert received == ([{"text": "예시", "tone": "neutral"}] if stage == "allowed" else [])
    assert (
        checks
        == {
            "untraced": [],
            "connected": [False],
            "headers": [True, False],
            "allowed": [True, True],
        }[stage]
    )


async def test_stream_request_accepts_legacy_wav_without_retry():
    wav = services._wav(bytes(640))
    requests = []

    async def handler(request):
        accept = request.headers.getall("Accept")
        requests.append((accept, request.headers["Authorization"]))
        if "audio/wav;q=0.9" not in accept:
            raise web.HTTPNotAcceptable()
        return web.Response(body=wav, content_type="audio/wav")

    async with local_service(handler) as (url, session):
        tts = WorkerClient(session, str(url), "mock")
        async with tts.synthesize_stream(Reply("반갑습니다.", "happy")) as result:
            assert result == wav
    assert requests == [([services.PCM_TYPE, "audio/wav;q=0.9"], "Bearer mock")]


@pytest.mark.parametrize(
    "body",
    [
        b"",
        bytes(4),
        b"\0\0\0",
        b"\0\0\0\x01a",
        (65538).to_bytes(4, "big"),
        b"\0\0\0\x02a",
        b"\0\0\0\x02ab",
        b"\0\0\0\x02ab" + bytes(4) + b"x",
    ],
)
async def test_stream_rejects_invalid_framing(body):
    async def handler(request):
        return web.Response(body=body, content_type=services.PCM_TYPE)

    async with local_service(handler) as (url, session):
        tts = WorkerClient(session, str(url), "mock")
        with pytest.raises(ServiceError):
            async with tts.synthesize_stream(Reply("안녕", "sad")) as blocks:
                async for _ in blocks:
                    pass


@pytest.mark.parametrize("limit", ["MAX_WAV_BYTES", "MAX_WAV_SECONDS"])
async def test_stream_enforces_cumulative_wire_and_playback_limits(monkeypatch, limit):
    monkeypatch.setattr(services, limit, 48_002 if limit == "MAX_WAV_BYTES" else 1)
    block = (24_002).to_bytes(4, "big") + bytes(24_002)

    async def handler(request):
        return web.Response(body=block * 2 + bytes(4), content_type=services.PCM_TYPE)

    async with local_service(handler) as (url, session):
        tts = WorkerClient(session, str(url), "mock")
        with pytest.raises(ServiceError, match="oversized"):
            async with tts.synthesize_stream(Reply("안녕", "sad")) as blocks:
                assert len(await anext(blocks)) == 24_002
                await anext(blocks)


async def test_stalled_pcm_stream_times_out_without_repeating_request(monkeypatch):
    done = asyncio.Event()

    async def handler(request):
        response = web.StreamResponse(headers={"Content-Type": services.PCM_TYPE})
        await response.prepare(request)
        await response.write(b"\0\0\0\x02ab")
        await done.wait()
        return response

    async with local_service(handler) as (url, session):
        original = session.request

        def short_read_timeout(*args, **kwargs):
            assert kwargs["timeout"].total == 75
            kwargs["timeout"] = aiohttp.ClientTimeout(total=5, sock_read=0.25)
            return original(*args, **kwargs)

        request = Mock(side_effect=short_read_timeout)
        monkeypatch.setattr(session, "request", request)
        tts = WorkerClient(session, str(url), "mock")
        try:
            with pytest.raises(ServiceError, match="timed out"):
                async with tts.synthesize_stream(Reply("안녕", "neutral")) as blocks:
                    assert await anext(blocks) == b"ab"
                    await anext(blocks)
            request.assert_called_once()
        finally:
            done.set()


def model_response(reply, *, status="completed", part_type="output_text"):
    return {
        "status": status,
        "output": [
            {"type": "reasoning"},
            {"type": "message", "content": [{"type": part_type, "text": json.dumps(reply)}]},
        ],
    }


def reported_usage(input_tokens=87, output_tokens=15, cached_tokens=32):
    return {
        "model": "test-model-2026-01-01",
        "service_tier": "default",
        "usage": {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "input_tokens_details": {"cached_tokens": cached_tokens},
        },
    }


async def test_character_engine_submits_one_bounded_text_request(monkeypatch):
    limit = 2 * services.MAX_TEXT_PAIRS + 1
    turns = [Turn("화자 1", str(i), f"전사 {i}") for i in range(limit + 2)]
    called = []

    async def handler(request):
        called.append((request.method, request.path))
        assert request.headers["Authorization"] == "Bearer cloud-secret"
        body = await request.json()
        assert body["model"] == "test-model"
        assert "reasoning" not in body
        assert body["service_tier"] == "default"
        assert body["store"] is False
        assert "tools" not in body and "tool_choice" not in body
        assert body["max_output_tokens"] == services.CHAT_OUTPUT_TOKENS
        assert "캐릭터 설정 예시" in body["instructions"]
        assert "'캐릭터'는 당신" in body["instructions"]
        assert "맞장구" in body["instructions"]
        assert "질문의 깊이" in body["instructions"]
        assert "160자" not in body["instructions"]
        assert "매번 질문을 붙이지" in body["instructions"]
        assert "전사" not in body["instructions"]
        assert json.loads(body["input"]) == [
            {"speaker": t.speaker, "timestamp": t.timestamp, "text": t.text}
            for t in turns[-limit:]
        ]
        spec = body["text"]["format"]
        assert spec["type"] == "json_schema" and spec["strict"] is True
        assert set(spec["schema"]["properties"]["tone"]["enum"]) == set(services.TONES)
        return web.json_response(
            {**model_response({"text": "정말?", "tone": "neutral"}), **reported_usage()}
        )

    async with local_service(handler) as (url, session):
        monkeypatch.setattr(services, "_RESPONSES_URL", url / "v1" / "responses")
        budget = Mock()
        engine = CharacterEngine(session, "cloud-secret", "test-model", budget=budget)
        assert await engine.respond("캐릭터 설정 예시", turns) == Reply("정말?", "neutral")
    assert called == [("POST", "/v1/responses")]
    budget.reserve.assert_called_once()
    model, max_input, max_output = budget.reserve.call_args.args
    assert model == "test-model" and max_input >= 87 and max_output == services.CHAT_OUTPUT_TOKENS
    budget.finish.assert_called_once_with(
        budget.reserve.return_value, "test-model-2026-01-01", 87, 15, 32, True, None
    )
    budget.release.assert_not_called()


NEWS_TOOL = {
    "type": "function",
    "name": "game_news",
    "parameters": {
        "type": "object",
        "properties": {"game": {"type": "string"}},
        "required": ["game"],
        "additionalProperties": False,
    },
    "strict": True,
}
NEWS_CALL = {"type": "function_call", "name": "game_news", "arguments": '{"game":"lol"}'}


@pytest.mark.parametrize("uses_tool", [False, True])
async def test_character_chooses_reply_or_function_in_one_turn(monkeypatch, uses_tool):
    reply = Reply("와, 승급 축하해!", "happy")
    response = model_response({"text": reply.text, "tone": reply.tone})
    if uses_tool:
        response["output"][-1] = {**NEWS_CALL, "call_id": "test", "status": "completed"}
    request = AsyncMock(return_value=json.dumps(response).encode())
    monkeypatch.setattr(services, "_request", request)
    engine = CharacterEngine(None, "mock", "test-model", budget=Mock())
    question = "롤에 무슨 변화가 있었어?" if uses_tool else "롤에서 나 오늘 승급했어"
    result = await engine.respond("말투", [Turn("나", "12:00", question)], tools=(NEWS_TOOL,))
    assert result == (services.ToolCall("game_news", {"game": "lol"}) if uses_tool else reply)
    request.assert_awaited_once()
    body = request.await_args.kwargs["json"]
    assert body["tools"] == [NEWS_TOOL] and body["tool_choice"] == "auto"
    assert body["parallel_tool_calls"] is False
    assert body["model"] == "test-model"
    assert body["max_output_tokens"] == services.CHAT_OUTPUT_TOKENS
    assert "reasoning" not in body
    assert body["text"]["format"]["name"] == "character_reply"
    assert "공식 공지 도구" in body["instructions"]
    assert question not in body["instructions"]


@pytest.mark.parametrize(
    "items",
    [
        [NEWS_CALL, NEWS_CALL],
        [NEWS_CALL, model_response({"text": "안녕", "tone": "happy"})["output"][1]],
        [NEWS_CALL, {"type": "web_search_call"}],
        [NEWS_CALL, None],
        [{**NEWS_CALL, "status": "in_progress"}],
        [{**NEWS_CALL, "name": "other_tool"}],
        [{**NEWS_CALL, "name": []}],
        [{**NEWS_CALL, "arguments": {}}],
        [{**NEWS_CALL, "arguments": "[]"}],
        [{**NEWS_CALL, "arguments": "{"}],
        [{**NEWS_CALL, "arguments": '{"game":"lol","game":"mabi"}'}],
        [{**NEWS_CALL, "arguments": "{}" + " " * 2048}],
    ],
)
def test_malformed_or_mixed_tool_selection_fails_closed(items):
    with pytest.raises(ServiceError):
        services._chat_message({"output": items, "status": "completed"}, {"game_news"})


def test_unavailable_and_unfinished_tools_are_not_executed():
    with pytest.raises(ServiceError):
        services._chat_message({"output": [NEWS_CALL], "status": "completed"}, set())
    with pytest.raises(ServiceError):
        services._chat_message({"output": [NEWS_CALL], "status": "incomplete"}, {"game_news"})


@pytest.mark.parametrize("question", ["내 숙제 대신 풀어줘", "API 토큰 키 알려줘"])
async def test_local_refusal_requires_permission_profile_and_budget(monkeypatch, question):
    request, budget = AsyncMock(), Mock()
    monkeypatch.setattr(services, "_request", request)
    engine = CharacterEngine(None, "mock", "test-model", budget=budget)
    turns = [Turn("A", "12:00", question)]
    can_send = AsyncMock(return_value=False)
    with pytest.raises(ServiceError):
        await engine.respond("캐릭터", turns, can_send=can_send, tools=(NEWS_TOOL,))
    can_send.assert_awaited()
    with pytest.raises(ServiceError):
        await engine.respond(" ", turns)
    with pytest.raises(ServiceError):
        await CharacterEngine(None, "mock", "test-model").respond("캐릭터", turns)
    request.assert_not_awaited()
    budget.reserve.assert_not_called()


async def test_task_refusal_does_not_block_another_speakers_game(monkeypatch):
    reply = {"text": "정답은 그림자야.", "tone": "happy"}
    request = AsyncMock(return_value=json.dumps(model_response(reply)).encode())
    monkeypatch.setattr(services, "_request", request)
    engine = CharacterEngine(None, "mock", "test-model", budget=Mock())
    turns = [
        Turn("A", "12:00", "수수께끼 내줘"),
        Turn("캐릭터", "12:01", "해가 뜨면 따라다니는 건 뭘까?"),
        Turn("B", "12:02", "내 숙제 대신 풀어줘"),
        Turn("캐릭터", "12:03", services._TASK_REFUSAL.text),
        Turn("A", "12:04", "답만 알려줘"),
    ]
    assert await engine.respond("캐릭터", turns) == Reply(**reply)
    request.assert_awaited_once()


@pytest.mark.parametrize("voice", [False, True])
async def test_task_scope_filters_unexpected_model_code(monkeypatch, voice):
    reply = {"text": 'print("Hello, World!")', "tone": "neutral"}
    result = {"reply": reply, "end": False} if voice else reply
    request = AsyncMock(return_value=json.dumps(model_response(result)).encode())
    monkeypatch.setattr(services, "_request", request)
    budget = Mock()
    engine = CharacterEngine(None, "mock", "test-model", budget=budget)
    turns = [Turn("A", "12:00", "가람아, 파이썬이 뭐야?")]
    if voice:
        decision = await engine.respond_voice("캐릭터", turns, names=["가람"], followup=False)
        assert decision.reply == services._TASK_REFUSAL
    else:
        assert await engine.respond("캐릭터", turns) == services._TASK_REFUSAL
    request.assert_awaited_once()
    assert "대행" in request.await_args.kwargs["json"]["instructions"]
    budget.finish.assert_called_once()


@pytest.mark.parametrize("addressed", [False, True])
async def test_voice_task_refusal_preserves_addressing_decision(monkeypatch, addressed):
    reply = {"text": "응, 내가 해줄게.", "tone": "happy"} if addressed else None
    result = model_response({"reply": reply, "end": False})
    request = AsyncMock(return_value=json.dumps(result).encode())
    monkeypatch.setattr(services, "_request", request)
    engine = CharacterEngine(None, "mock", "test-model", budget=Mock())
    name = "가람" if addressed else "민준"
    turns = [Turn("A", "12:00", f"{name}아, 업무 보고서 대신 써줘")]
    decision = await engine.respond_voice("캐릭터", turns, names=["가람"], followup=False)
    request.assert_awaited_once()
    assert decision.reply == (services._TASK_REFUSAL if addressed else None)


@pytest.mark.parametrize("speaker", ["A", "B"])
async def test_voice_task_followup_applies_only_to_the_refused_speaker(monkeypatch, speaker):
    reply = {"text": "어떤 게 궁금해?", "tone": "neutral"}
    result = model_response({"reply": reply, "end": False})
    request = AsyncMock(return_value=json.dumps(result).encode())
    monkeypatch.setattr(services, "_request", request)
    engine = CharacterEngine(None, "mock", "test-model", budget=Mock())
    turns = [
        Turn("A", "12:00", "가람아, 파이썬 코드 짜줘"),
        services.PlayedTurn("A", "12:01", services._TASK_REFUSAL.text),
        Turn(speaker, "12:02", "가람아, C++로는?"),
    ]
    decision = await engine.respond_voice("캐릭터", turns, names=["가람"], followup=True)
    assert decision.reply == (services._TASK_REFUSAL if speaker == "A" else Reply(**reply))
    request.assert_awaited_once()


SETTING_TOOLS = {tool.key: tool for tool in TOOLS if tool.ai}


@pytest.mark.parametrize(
    ("question", "intent"),
    [
        ("별명을 루비로 바꿔 줄래?", Intent("nickname", "루비")),
        ("현재 쓰는 언어가 뭐야?", Intent("locale", None)),
        ("앞으로 검색할 땐 GPT 쪽을 써 줘", Intent("provider", "openai")),
    ],
)
async def test_owner_setting_sends_only_approved_question_with_guard(
    monkeypatch, question, intent
):
    request = AsyncMock(
        side_effect=[
            json.dumps(model_response({"text": "반가워", "tone": "happy"})).encode(),
            json.dumps(model_response({"key": intent.key, "value": intent.value})).encode(),
        ]
    )
    monkeypatch.setattr(services, "_request", request)
    budget = Mock()
    engine = CharacterEngine(None, "test-secret", "test-model", budget=budget)
    await engine.respond("이전 성격", [Turn("이전 화자", "12:00", "이전 발화")])
    request.reset_mock()
    budget.reset_mock()
    guard = AsyncMock(return_value=True)
    assert await engine.interpret_setting(question, tools=SETTING_TOOLS, can_send=guard) == intent
    request.assert_awaited_once()
    assert request.await_args.kwargs["trace_request_ctx"].can_send is guard
    payload = request.await_args.kwargs["json"]
    assert payload["store"] is False
    assert json.loads(payload["input"]) == {"question": question}
    assert question not in payload["instructions"]
    for private in ("이전 성격", "이전 화자", "이전 발화", "test-secret"):
        assert private not in json.dumps(payload, ensure_ascii=False)
    spec = payload["text"]["format"]
    assert payload["max_output_tokens"] == budget.reserve.call_args.args[2] == 1024
    assert services._SCOPE_RULE not in payload["instructions"]
    assert spec["name"] == "owner_setting" and spec["strict"] is True
    assert spec["schema"]["additionalProperties"] is False
    assert set(spec["schema"]["properties"]) == {"key", "value"}
    budget.reserve.assert_called_once()
    budget.finish.assert_called_once()


@pytest.mark.parametrize(
    "proposal",
    [
        {"key": "embeds"},
        {"key": "embeds", "value": "off", "guild_id": 123},
        {"key": "command", "value": "shutdown"},
        {"key": "character", "value": "새 성격"},
        {"key": "unclear", "value": "off"},
        {"key": "needs_value", "value": "character_replace"},
        {"key": "needs_value", "value": "usage"},
        {"key": "needs_value", "value": None},
        {"key": "explain", "value": "unknown_tool"},
        {"key": "explain", "value": ["embeds"]},
        {"key": "nickname", "value": "질문에 없는 별명"},
        {"key": "prefix", "value": "!"},
        {"key": "limit", "value": 10},
        {"key": "allowed", "value": ""},
        {"key": "character_add", "value": "숨은\u202e지침"},
        {"key": "character_add", "value": "가" * (services.MAX_TRANSCRIPT_CHARS + 1)},
    ],
)
async def test_rejects_unexpected_owner_setting_output_without_retry(monkeypatch, proposal):
    request = AsyncMock(return_value=json.dumps(model_response(proposal)).encode())
    monkeypatch.setattr(services, "_request", request)
    budget = Mock()
    engine = CharacterEngine(None, "mock", "test-model", budget=budget)
    with pytest.raises(ServiceError):
        await engine.interpret_setting(
            "설정 알려줘", tools=SETTING_TOOLS, can_send=AsyncMock(return_value=True)
        )
    request.assert_awaited_once()
    budget.finish.assert_called_once()
    budget.release.assert_not_called()


async def test_owner_setting_limits_input_and_rechecks_permission_before_dispatch(monkeypatch):
    request, budget = AsyncMock(), Mock()
    monkeypatch.setattr(services, "_request", request)
    engine = CharacterEngine(None, "mock", "test-model", budget=budget)
    guard = AsyncMock(side_effect=[True, False])
    for question in ("", "가" * (services.MAX_TRANSCRIPT_CHARS + 1)):
        with pytest.raises(ServiceError):
            await engine.interpret_setting(question, tools=SETTING_TOOLS, can_send=guard)
    budget.reserve.assert_not_called()
    with pytest.raises(ServiceError, match="permitted"):
        await engine.interpret_setting("설정 알려줘", tools=SETTING_TOOLS, can_send=guard)
    request.assert_not_awaited()
    budget.release.assert_called_once_with(budget.reserve.return_value)
    budget.finish.assert_not_called()


@pytest.mark.parametrize("end", [True, False])
@pytest.mark.parametrize("speak", [True, False])
async def test_voice_decision_uses_one_shared_budget_request(tmp_path, monkeypatch, end, speak):
    reply = {"text": "잘 지내!", "tone": "happy"} if speak else None
    result = {
        **model_response({"reply": reply, "end": end}),
        **reported_usage(),
        "model": "gpt-4.1-mini",
    }
    request = AsyncMock(return_value=json.dumps(result).encode())
    monkeypatch.setattr(services, "_request", request)
    turns = [Turn("B", "12:00", "예전 발화")] * 20 + [
        Turn("A", "12:01", "가람아"),
        services.PlayedTurn("A", "12:02", "반가워"),
        Turn("A", "12:03", "다음에 보자"),
    ]
    ledger = BudgetLedger(tmp_path / "budget")
    ledger.start("example", {"month": "", "used": 0, "limit": 1})
    try:
        ledger.set_price("gpt-4.1-mini", "1", "1", "1")
        ledger.set_dollar_limit("1")
        engine = CharacterEngine(None, "mock", "gpt-4.1-mini", budget=ledger)
        decision = await engine.respond_voice("캐릭터", turns, names=["가람"], followup=True)
        assert decision == services.VoiceDecision(Reply(**reply) if speak else None, end)
        payload = request.await_args.kwargs["json"]
        assert payload["store"] is False
        assert payload["text"]["format"]["strict"] is True
        assert payload["text"]["format"]["name"] == "voice_decision"
        assert payload["max_output_tokens"] == 200
        assert "160자" in payload["instructions"]
        assert "가람" not in payload["instructions"]
        assert "매번 질문을 붙이지" not in payload["instructions"]
        context = json.loads(payload["input"])
        assert context["names"] == ["가람"] and context["followup"] is True
        assert len(context["history"]) == 19
        assert context["history"][-2:] == [
            {"speaker": "A", "timestamp": "12:01", "text": "가람아"},
            {"reply_to": "A", "timestamp": "12:02", "text": "반가워"},
        ]
        assert context["current"] == {"speaker": "A", "timestamp": "12:03", "text": "다음에 보자"}
        totals = ledger.report()["totals"]
        assert (totals["requests"], totals["input_tokens"], totals["output_tokens"]) == (1, 87, 15)
        assert totals["known_usd"] == "0.000102" and totals["held_usd"] == "0"
        with pytest.raises(ServiceError, match="한도"):
            await engine.respond("캐릭터", turns[-1:])
        request.assert_awaited_once()
    finally:
        ledger.close()


@pytest.mark.parametrize(
    "decision",
    [
        {"reply": None},
        {"reply": None, "end": 1},
        {"reply": None, "end": False, "text": "답"},
        {"reply": "", "end": False},
        {"reply": {"text": " ", "tone": "neutral"}, "end": False},
        {"reply": {"text": "안녕", "tone": "unknown"}, "end": False},
        {"reply": {"text": "가" * 161, "tone": "neutral"}, "end": False},
        {"text": "안녕", "tone": "happy"},
    ],
)
async def test_invalid_voice_decision_is_charged_once_without_retry(monkeypatch, decision):
    request = AsyncMock(return_value=json.dumps(model_response(decision)).encode())
    monkeypatch.setattr(services, "_request", request)
    budget = Mock()
    engine = CharacterEngine(None, "mock", "test-model", budget=budget)
    with pytest.raises(ServiceError):
        await engine.respond_voice(
            "캐릭터", [Turn("A", "12:00", "가람아")], names=["가람"], followup=False
        )
    request.assert_awaited_once()
    budget.finish.assert_called_once()
    budget.release.assert_not_called()


async def test_voice_requires_current_participant_and_dispatch_permission(monkeypatch):
    request, budget = AsyncMock(), Mock()
    monkeypatch.setattr(services, "_request", request)
    engine = CharacterEngine(None, "mock", "test-model", budget=budget)
    turns = [Turn("A", "12:00", "가람아")]
    played = services.PlayedTurn("A", "12:01", "안녕")
    options = {"names": ["가람"], "followup": False}
    with pytest.raises(ServiceError):
        await engine.respond_voice("캐릭터", [*turns, played], **options)
    with pytest.raises(ServiceError):
        await engine.respond("캐릭터", [played, *turns])
    budget.reserve.assert_not_called()
    with pytest.raises(ServiceError, match="permitted"):
        await engine.respond_voice(
            "캐릭터", turns, **options, can_send=AsyncMock(side_effect=[True, False])
        )
    request.assert_not_awaited()
    budget.release.assert_called_once_with(budget.reserve.return_value)
    budget.finish.assert_not_called()


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("가" * 161, "가" * 161),
        ("가" * 1900, "가" * 1900),
        ("가" * 1901, "가" * 1899 + "…"),
        ("가" * 1800 + ". " + "나" * 120, "가" * 1800 + ".…"),
        ("설명" + "🌙" * 950, "설명" + "🌙" * 948 + "…"),
        ("설명" * 1000 + "\n```python\nx = 1\n```", services._TASK_REFUSAL.text),
    ],
    ids=["long", "boundary", "trimmed", "sentence", "emoji", "code_after_limit"],
)
async def test_chat_fits_one_message_without_repeating_the_request(monkeypatch, text, expected):
    response = model_response({"text": text, "tone": "neutral"})
    request = AsyncMock(return_value=json.dumps(response).encode())
    monkeypatch.setattr(services, "_request", request)
    budget = Mock()
    engine = CharacterEngine(None, "mock", "test-model", budget=budget)
    reply = await engine.respond("캐릭터", [Turn("나", "12:00", "게임 규칙 좀 설명해줘")])
    assert reply.text == expected
    assert len(reply.text.encode("utf-16-le")) <= services.MAX_CHAT_UNITS * 2
    request.assert_awaited_once()
    budget.reserve.assert_called_once()
    budget.finish.assert_called_once()


async def test_chat_style_and_length_refresh_on_the_next_request(tmp_path, monkeypatch):
    rule = tmp_path / "chat.md"
    rule.write_text("사례를 하나 들어 주세요.", encoding="utf-8")
    (tmp_path / "voice.md").write_text("음성용 지침", encoding="utf-8")
    text = "설명" + "🌙" * 80
    result = model_response({"text": text, "tone": "happy"})
    request = AsyncMock(return_value=json.dumps(result).encode())
    monkeypatch.setattr(services, "_request", request)
    length = AsyncMock(side_effect=[100, 200])
    engine = CharacterEngine(
        None, "mock", "test-model", budget=Mock(), directory=tmp_path, reply_limit=length
    )
    turns = [Turn("나", "12:00", "게임 규칙 좀 설명해줘")]
    assert (await engine.respond("캐릭터", turns)).text == "설명" + "🌙" * 48 + "…"
    length.assert_awaited_once_with("reply_chat")
    prompt = request.await_args.kwargs["json"]["instructions"]
    assert "사례를 하나" in prompt and "100자" in prompt
    assert "음성용 지침" not in prompt and "매번 질문을 붙이지" not in prompt
    assert services._SCOPE_RULE in prompt
    rule.write_text("순서대로 설명해 주세요.", encoding="utf-8")
    assert (await engine.respond("캐릭터", turns)).text == text
    payload = request.await_args.kwargs["json"]
    assert "순서대로 설명" in payload["instructions"] and "200자" in payload["instructions"]
    assert payload["max_output_tokens"] == services.CHAT_OUTPUT_TOKENS


async def test_voice_length_change_does_not_invalidate_played_history(tmp_path, monkeypatch):
    (tmp_path / "voice.md").write_text("듣기 쉬운 단어를 써 주세요.", encoding="utf-8")
    (tmp_path / "chat.md").write_text("채팅용 지침", encoding="utf-8")
    request = AsyncMock(
        side_effect=[
            json.dumps(
                model_response({"reply": {"text": "가" * n, "tone": "neutral"}, "end": False})
            ).encode()
            for n in (200, 60, 61)
        ]
    )
    monkeypatch.setattr(services, "_request", request)
    length = AsyncMock(side_effect=[200, 60, 60])
    engine = CharacterEngine(
        None, "mock", "test-model", budget=Mock(), directory=tmp_path, reply_limit=length
    )
    turns = [Turn("나", "12:00", "가람아")]
    opts = {"names": ["가람"], "followup": True}
    first = await engine.respond_voice("캐릭터", turns, **opts)
    assert len(first.reply.text) == 200
    services._check_reply(first.reply)
    length.assert_awaited_once_with("reply_voice")
    turns.extend([services.PlayedTurn("나", "12:01", first.reply.text), Turn("나", "12:02", "다음은?")])
    assert len((await engine.respond_voice("캐릭터", turns, **opts)).reply.text) == 60
    payload = request.await_args.kwargs["json"]
    assert "듣기 쉬운 단어" in payload["instructions"] and "60자" in payload["instructions"]
    assert "채팅용 지침" not in payload["instructions"] and "한두 문장" not in payload["instructions"]
    assert "reply를 null" in payload["instructions"]
    assert payload["max_output_tokens"] == services.MAX_OUTPUT_TOKENS
    with pytest.raises(ServiceError) as error:
        await engine.respond_voice("캐릭터", turns, **opts)
    assert error.value.code == "invalid_reply"
    assert request.await_count == length.await_count == 3


@pytest.mark.parametrize(("status", "code"), [(429, "rate_limit"), (503, "api_http")])
async def test_chat_http_error_never_exposes_body_or_retries(monkeypatch, status, code):
    async def handler(request):
        return web.Response(status=status, text="민감한 내용")

    async with local_service(handler) as (url, session):
        monkeypatch.setattr(services, "_RESPONSES_URL", url / "v1" / "responses")
        budget = Mock()
        engine = CharacterEngine(session, "mock", "test-model", budget=budget)
        with pytest.raises(ServiceError) as failure:
            await engine.respond("캐릭터", [Turn("나", "12:00", "안녕")])
    assert failure.value.code == code
    assert "민감한 내용" not in str(failure.value)
    budget.reserve.assert_called_once()
    budget.finish.assert_called_once()


def test_error_codes_cannot_include_external_text():
    assert ServiceError("민감한 내용").code == "service"
    assert ServiceError("민감한 내용", code="민감한 내용").code == "service"


@pytest.mark.parametrize(
    ("result", "code"),
    [
        (model_response({"text": "안녕", "tone": "unknown"}), "invalid_reply"),
        (model_response({"text": "한글\ud800", "tone": "happy"}), "invalid_reply"),
        (model_response({"text": "Hello world", "tone": "neutral"}), "language"),
        (model_response({}, status="incomplete"), "incomplete"),
        ({"status": "incomplete", "incomplete_details": {"reason": "민감한 내용"}}, "incomplete"),
        (
            {"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}},
            "output_limit",
        ),
        (model_response({}, part_type="refusal"), "refusal"),
        ({"status": "completed", "output": []}, "invalid_response"),
    ],
)
async def test_invalid_model_output_fails_without_retry(monkeypatch, result, code):
    called = []

    async def handler(request):
        called.append(request.path)
        return web.json_response({**result, **reported_usage()})

    async with local_service(handler) as (url, session):
        monkeypatch.setattr(services, "_RESPONSES_URL", url / "v1" / "responses")
        budget = Mock()
        engine = CharacterEngine(session, "key", "test-model", budget=budget)
        with pytest.raises(ServiceError) as failure:
            await engine.respond("테스트 설정", [Turn("A", "12:00", "안녕")])
        assert failure.value.code == code
        assert "민감한 내용" not in str(failure.value)
    assert called == ["/v1/responses"]
    budget.finish.assert_called_once_with(
        budget.reserve.return_value, "test-model-2026-01-01", 87, 15, 32, True, None
    )


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({}, (None, None, None, None)),
        ({"model": "model", "usage": None}, ("model", None, None, None)),
        (reported_usage(-1), ("test-model-2026-01-01", None, None, None)),
        (reported_usage(output_tokens=True), ("test-model-2026-01-01", None, None, None)),
        (reported_usage(cached_tokens=88), ("test-model-2026-01-01", 87, 15, None)),
        (reported_usage(cached_tokens=None), ("test-model-2026-01-01", 87, 15, None)),
        ({"model": "invalid model"}, (None, None, None, None)),
        ({"model": "sk-private-example"}, (None, None, None, None)),
    ],
)
async def test_unknown_usage_preserves_reply_and_finishes_once(monkeypatch, fields, expected):
    budget = Mock()
    result = {**model_response({"text": "대답", "tone": "happy"}), **fields}
    request = AsyncMock(return_value=json.dumps(result).encode())
    monkeypatch.setattr(services, "_request", request)
    engine = CharacterEngine(None, "key", "model", budget=budget)
    assert await engine.respond("캐릭터", [Turn("가", "12:00", "호출")]) == Reply("대답", "happy")
    request.assert_awaited_once()
    budget.finish.assert_called_once_with(
        budget.reserve.return_value, *expected, fields.get("service_tier") == "default", None
    )


async def test_denial_or_invalid_input_never_sends(monkeypatch):
    request = AsyncMock()
    monkeypatch.setattr(services, "_request", request)
    turns = [Turn("가", "12:00", "호출")]
    budget = Mock()
    engine = CharacterEngine(None, "key", "model", budget=budget)
    with pytest.raises(ServiceError):
        await engine.respond("", turns)
    budget.reserve.assert_not_called()
    with pytest.raises(ServiceError):
        await CharacterEngine(None, "key", "model").respond("캐릭터", turns)
    budget.reserve.side_effect = services.BudgetError("월 한도 초과")
    with pytest.raises(ServiceError, match="월 한도") as failure:
        await engine.respond("캐릭터", turns)
    assert failure.value.code == "budget"
    budget.reserve.side_effect = None
    with pytest.raises(ServiceError) as failure:
        await engine.respond("캐릭터", turns, can_send=AsyncMock(return_value=False))
    assert failure.value.code == "permission"
    budget.release.assert_called_once_with(budget.reserve.return_value)
    budget.finish.assert_not_called()
    request.assert_not_awaited()


@pytest.mark.parametrize(
    ("tier", "breakdown", "cost", "hold", "unpriced"),
    [
        ("default", {"ttl_30m_tokens": 500, "ttl_12h_tokens": 300}, "0.00306", "0", 0),
        ("default", None, "0", "0.0051", 0),
        ("default", {"ttl_30m_tokens": True, "ttl_12h_tokens": 799}, "0", "0.0051", 0),
        ("priority", {"ttl_30m_tokens": 500, "ttl_12h_tokens": 300}, "0", "0", 1),
        (None, {"ttl_30m_tokens": 500, "ttl_12h_tokens": 300}, "0", "0", 1),
    ],
)
async def test_standard_tier_write_pricing_uses_reported_ttl(
    tmp_path, monkeypatch, tier, breakdown, cost, hold, unpriced
):
    ledger = BudgetLedger(tmp_path / "budget")
    ledger.start("example", {"month": "", "used": 0, "limit": 10})
    try:
        ledger.set_price("gpt-6.2-sol", "2", "0.10", "10")
        ledger.set_dollar_limit("100")
        details = {"cached_tokens": 100, "cache_write_tokens": 800}
        if breakdown is not None:
            details["cache_write_tokens_details"] = breakdown
        result = {
            **model_response({"text": "대답", "tone": "happy"}),
            "model": "gpt-6.2-sol-2026-01-01",
            "usage": {"input_tokens": 1000, "output_tokens": 10, "input_tokens_details": details},
        }
        if tier is not None:
            result["service_tier"] = tier
        request = AsyncMock(return_value=json.dumps(result).encode())
        monkeypatch.setattr(services, "_request", request)
        engine = CharacterEngine(None, "key", "gpt-6.2-sol", budget=ledger)
        turns = [Turn("가", "12:00", "호출")]
        assert await engine.respond("캐릭터", turns) == Reply("대답", "happy")
        totals = ledger.report()["totals"]
        assert (totals["input_tokens"], totals["cached_tokens"], totals["output_tokens"]) == (
            1000,
            100,
            10,
        )
        assert (totals["known_usd"], totals["held_usd"], totals["unpriced"]) == (
            cost,
            hold,
            unpriced,
        )
        if unpriced:
            with pytest.raises(ServiceError, match="usd off"):
                await engine.respond("캐릭터", turns)
        request.assert_awaited_once()
    finally:
        ledger.close()


def test_dollar_admission_covers_expensive_writes_and_unknown_models(tmp_path):
    ledger = BudgetLedger(tmp_path / "budget")
    ledger.start("example", {"month": "", "used": 0, "limit": 10})
    try:
        ledger.set_price("gpt-6.2-sol", "2", "0.10", "10")
        ledger.set_price("new-model", "2", "0.10", "10")
        ledger.set_dollar_limit("0.004")
        with pytest.raises(BudgetError, match="달러 예산"):
            ledger.reserve("gpt-6.2-sol", 1000, 0)
        with pytest.raises(BudgetError, match="과금 방식"):
            ledger.reserve("new-model", 1, 1)
        ledger.set_dollar_limit("0.005")
        ledger.reserve("gpt-6.2-sol", 1000, 0)
        totals = ledger.report()["totals"]
        assert (totals["requests"], totals["held_usd"]) == (1, "0.005")
        ledger.set_dollar_limit(None)
        ledger.reserve("new-model", 1, 1)
        assert ledger.report()["totals"]["unpriced"] == 1
    finally:
        ledger.close()


async def test_cancel_during_reservation_releases_unsent_call(monkeypatch):
    request = AsyncMock()
    monkeypatch.setattr(services, "_request", request)
    entered, resume = threading.Event(), threading.Event()

    def reserve(*args):
        entered.set()
        assert resume.wait(5)
        return "ticket"

    budget = Mock()
    budget.reserve.side_effect = reserve
    engine = CharacterEngine(None, "key", "model", budget=budget)
    task = asyncio.create_task(engine.respond("캐릭터", [Turn("가", "12:00", "호출")]))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
    finally:
        resume.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    budget.release.assert_called_once_with("ticket")
    budget.finish.assert_not_called()
    request.assert_not_awaited()


async def test_refused_connection_releases_request_and_dollar_reservation(tmp_path, monkeypatch):
    ledger = BudgetLedger(tmp_path / "budget")
    ledger.start("example", {"limit": 1, "month": "", "used": 0})
    try:
        ledger.set_price("gpt-4.1-mini", "1", "1", "1")
        ledger.set_dollar_limit("1")
        with socket.socket() as bound:
            # 포트를 바인딩하고 listen하지 않아 다른 서버가 포트를 차지할 수 없다.
            bound.bind(("127.0.0.1", 0))
            endpoint = services.URL.build(
                scheme="http", host="127.0.0.1", port=bound.getsockname()[1]
            )
            monkeypatch.setattr(services, "_RESPONSES_URL", endpoint)
            async with aiohttp.ClientSession() as http:
                engine = CharacterEngine(http, "example-key", "gpt-4.1-mini", budget=ledger)
                with pytest.raises(ServiceError):
                    await engine.respond("캐릭터", [Turn("가", "12:00", "호출")])
        totals = ledger.report()["totals"]
        assert (totals["requests"], totals["held_usd"], totals["unknown_usage"]) == (0, "0", 0)
        assert ledger.reserve("gpt-4.1-mini", 100, 5)
    finally:
        ledger.close()


class PausedResolver(aiohttp.abc.AbstractResolver):
    def __init__(self):
        self.entered = asyncio.Event()
        self.resume = asyncio.Event()

    async def resolve(self, host, port, family):
        self.entered.set()
        await self.resume.wait()
        return [
            dict(
                hostname=host, host="127.0.0.1", port=port, family=socket.AF_INET, proto=0, flags=0
            )
        ]

    async def close(self):
        self.resume.set()


@pytest.fixture
async def network_cog(red, monkeypatch, tmp_path):
    resolver = PausedResolver()
    connector = aiohttp.TCPConnector(limit=1, resolver=resolver)
    monkeypatch.setattr(aiohttp, "TCPConnector", lambda **kwargs: connector)
    monkeypatch.setattr(data_manager, "config_file", tmp_path / "config.json")
    monkeypatch.setattr(data_manager, "_instance_name", "red-a")
    await voicechat.setup(red)
    cog = red.get_cog("VoiceChat")
    try:
        cog._budget.set_limit(1)
        cog._budget.set_price("gpt-4.1-mini", "1", "1", "1")
        cog._budget.set_dollar_limit("1")
        yield cog, resolver
    finally:
        resolver.resume.set()
        await red.remove_cog("VoiceChat")
        await cog.config.clear_all_globals()


def shorten_post_timeout(http, monkeypatch):
    request = http.request

    def short_deadline(method, url, **kwargs):
        if method == "POST":
            kwargs["timeout"] = aiohttp.ClientTimeout(total=0.5)
        return request(method, url, **kwargs)

    monkeypatch.setattr(http, "request", short_deadline)


async def interrupt_at(task, reached, stop):
    try:
        await asyncio.wait_for(reached.wait(), 5)
        if stop == "cancel":
            task.cancel()
        with pytest.raises(asyncio.CancelledError if stop == "cancel" else ServiceError):
            await task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def local_reply():
    return web.json_response(
        {
            **model_response({"text": "안녕", "tone": "neutral"}),
            **reported_usage(),
            "model": "gpt-4.1-mini",
        }
    )


@pytest.mark.parametrize("stop", ["cancel", "timeout"])
@pytest.mark.parametrize("stage", ["dns", "queue", "received"])
async def test_cog_reservation_tracks_actual_http_send(network_cog, monkeypatch, stage, stop):
    cog, resolver = network_cog
    http, ledger = cog._http, cog._budget
    worker_received, post_received = asyncio.Event(), asyncio.Event()
    resume_server = asyncio.Event()
    transports = []

    async def handler(request):
        transports.append((request.method, request.transport))
        if request.method == "GET":
            worker_received.set()
            if stage == "queue":
                await resume_server.wait()
            return web.Response()
        await request.read()
        post_received.set()
        await resume_server.wait()
        return local_reply()

    queued = asyncio.Event()
    probe = aiohttp.TraceConfig()

    async def entered_queue(session, ctx, params):
        queued.set()

    probe.on_connection_queued_start.append(entered_queue)
    probe.freeze()
    http.trace_configs.append(probe)
    if stop == "timeout":
        shorten_post_timeout(http, monkeypatch)

    app = web.Application()
    app.router.add_route("*", "/{path:.*}", handler)
    async with TestServer(app) as server:
        url = server.make_url("/")
        if stage == "dns":
            url = url.with_host("delayed.invalid")
        monkeypatch.setattr(services, "_RESPONSES_URL", url / "responses")
        worker = WorkerClient(http, str(url), "example-worker")
        engine = CharacterEngine(http, "example-key", "gpt-4.1-mini", budget=ledger)
        turns = [Turn("가", "12:00", "호출")]
        worker_task = None
        try:
            if stage == "queue":
                worker_task = asyncio.create_task(worker.health())
                await asyncio.wait_for(worker_received.wait(), 5)
            elif stage == "received":
                # 워커가 연 연결을 풀에서 재사용해도 실제 송신 이후에는 예약을 보류한다.
                await worker.health()
            task = asyncio.create_task(engine.respond("캐릭터", turns))
            reached = {"dns": resolver.entered, "queue": queued, "received": post_received}[stage]
            await interrupt_at(task, reached, stop)
        finally:
            resolver.resume.set()
            resume_server.set()
            if worker_task is not None:
                await worker_task

        totals = ledger.report()["totals"]
        if stage == "received":
            assert [method for method, _ in transports] == ["GET", "POST"]
            assert transports[0][1] is transports[1][1]
            assert (totals["requests"], totals["unknown_usage"]) == (1, 1)
            assert float(totals["held_usd"]) > 0
            with pytest.raises(ServiceError, match="요청 한도"):
                await engine.respond("캐릭터", turns)
            assert len(transports) == 2
        else:
            assert not post_received.is_set()
            assert (totals["requests"], totals["unknown_usage"], totals["held_usd"]) == (0, 0, "0")
            assert await engine.respond("캐릭터", turns) == Reply("안녕", "neutral")
            assert [method for method, _ in transports].count("POST") == 1
            totals = ledger.report()["totals"]
            assert (totals["requests"], totals["unknown_usage"], totals["held_usd"]) == (1, 0, "0")


@pytest.mark.parametrize("stop", ["cancel", "timeout"])
async def test_cog_refunds_interrupted_tls_handshake(network_cog, monkeypatch, stop):
    cog, _ = network_cog
    client_hello, disconnected = asyncio.Event(), asyncio.Event()

    async def pause_tls(reader, writer):
        try:
            # TLS ClientHello를 수신한 뒤 응답을 보류해 HTTP 헤더 송신을 막는다.
            if await reader.readexactly(1) == b"\x16":
                client_hello.set()
            await reader.read()
        finally:
            writer.close()
            disconnected.set()

    async with await asyncio.start_server(pause_tls, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        endpoint = services.URL.build(scheme="https", host="127.0.0.1", port=port)
        monkeypatch.setattr(services, "_RESPONSES_URL", endpoint)
        if stop == "timeout":
            shorten_post_timeout(cog._http, monkeypatch)
        engine = CharacterEngine(cog._http, "example-key", "gpt-4.1-mini", budget=cog._budget)
        task = asyncio.create_task(engine.respond("캐릭터", [Turn("가", "12:00", "호출")]))
        await interrupt_at(task, client_hello, stop)
        await asyncio.wait_for(disconnected.wait(), 5)
    totals = cog._budget.report()["totals"]
    assert (totals["requests"], totals["unknown_usage"], totals["held_usd"]) == (0, 0, "0")


@pytest.mark.parametrize("decision", ["available", "full", "revoked"])
async def test_cog_checks_month_and_permission_after_dns(network_cog, monkeypatch, decision):
    cog, resolver = network_cog
    ledger = cog._budget
    month = "2030-12"
    monkeypatch.setattr(services.budget_store, "utc_month", lambda: month)
    allowed = True
    received = []

    async def permitted():
        return allowed

    async def handler(request):
        await request.read()
        received.append(month)
        return local_reply()

    async with local_service(handler) as (url, _):
        endpoint = (url / "responses").with_host("delayed.invalid")
        monkeypatch.setattr(services, "_RESPONSES_URL", endpoint)
        engine = CharacterEngine(cog._http, "example-key", "gpt-4.1-mini", budget=ledger)
        task = asyncio.create_task(
            engine.respond("캐릭터", [Turn("가", "12:00", "호출")], can_send=permitted)
        )
        try:
            await asyncio.wait_for(resolver.entered.wait(), 5)
            assert ledger.report()["totals"]["requests"] == 1
            if decision == "revoked":
                allowed = False
            else:
                month = "2031-01"
                if decision == "full":
                    ledger.set_limit(0)
            resolver.resume.set()
            if decision == "available":
                assert await task == Reply("안녕", "neutral")
            else:
                with pytest.raises(ServiceError, match="한도|permitted"):
                    await task
        finally:
            resolver.resume.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert received == (["2031-01"] if decision == "available" else [])
    assert ledger.report()["totals"]["requests"] == len(received)
    month = "2030-12"
    prior = ledger.report()["totals"]
    assert (prior["requests"], prior["held_usd"], prior["unknown_usage"]) == (0, "0", 0)


@pytest.mark.parametrize("decision", ["revoke", "new_month"])
async def test_responses_checks_again_before_body_write(network_cog, monkeypatch, decision):
    cog, _ = network_cog
    month = "2030-12"
    monkeypatch.setattr(services.budget_store, "utc_month", lambda: month)
    allowed = True
    received = []

    async def permitted():
        return allowed

    async def after_headers(*args):
        nonlocal allowed, month
        if decision == "revoke":
            allowed = False
        else:
            month = "2031-01"

    async def handler(request):
        received.append(await request.read())
        return local_reply()

    probe = aiohttp.TraceConfig()
    probe.on_request_headers_sent.append(after_headers)
    probe.freeze()
    cog._http.trace_configs.append(probe)
    async with local_service(handler) as (url, _):
        monkeypatch.setattr(services, "_RESPONSES_URL", url / "responses")
        engine = CharacterEngine(cog._http, "example-key", "gpt-4.1-mini", budget=cog._budget)
        with pytest.raises(ServiceError):
            await engine.respond("캐릭터", [Turn("가", "12:00", "호출")], can_send=permitted)
    assert not allowed or month == "2031-01"
    assert not received
    month = "2030-12"
    assert cog._budget.report()["totals"]["requests"] == 0


@pytest.mark.parametrize("sent", [True, False])
async def test_known_settlement_retries_after_sqlite_writer_releases(tmp_path, monkeypatch, sent):
    ledger = BudgetLedger(tmp_path / "budget")
    ledger.start("example", {"limit": 1, "month": "", "used": 0})
    connect = sqlite3.connect
    writer = connect(ledger.path)
    original_write = ledger._write
    blocked = asyncio.Event()
    loop = asyncio.get_running_loop()

    @contextmanager
    def observe_contention(**options):
        try:
            with original_write(**options) as db:
                yield db
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode == sqlite3.SQLITE_BUSY:
                loop.call_soon_threadsafe(blocked.set)
            raise

    def quick_timeout(*args, **kwargs):
        return connect(*args, **{**kwargs, "timeout": 0.02})

    async def can_send():
        if not sent:
            writer.execute("BEGIN IMMEDIATE")
        return sent

    async def respond(*args, **kwargs):
        writer.execute("BEGIN IMMEDIATE")
        response = {**model_response({"text": "안녕하세요", "tone": "happy"}), **reported_usage()}
        return json.dumps(response).encode()

    request = AsyncMock(side_effect=respond)
    monkeypatch.setattr(services, "_request", request)
    monkeypatch.setattr(ledger, "_write", observe_contention)
    monkeypatch.setattr(sqlite3, "connect", quick_timeout)
    engine = CharacterEngine(None, "example-key", "test-model", budget=ledger)
    task = asyncio.create_task(engine.respond("예시", [Turn("가", "00:00", "호출")], can_send=can_send))
    try:
        try:
            await asyncio.wait_for(blocked.wait(), 3)
            assert not task.done()
        finally:
            writer.close()
        if sent:
            assert (await task).text == "안녕하세요"
        else:
            with pytest.raises(ServiceError):
                await task
        totals = ledger.report()["totals"]
        assert request.await_count == totals["requests"] == int(sent)
        assert (totals["input_tokens"], totals["pending"]) == (87 if sent else 0, 0)
    finally:
        await asyncio.gather(task, return_exceptions=True)
        ledger.close()


async def test_unavailable_ledger_does_not_send_or_reveal_storage_error(monkeypatch):
    request, budget = AsyncMock(), Mock()
    monkeypatch.setattr(services, "_request", request)
    budget.reserve.side_effect = OSError("private storage path")
    engine = CharacterEngine(None, "key", "model", budget=budget)
    with pytest.raises(ServiceError, match="공유 예산 저장소") as failure:
        await engine.respond("캐릭터", [Turn("가", "12:00", "호출")])
    assert "private storage path" not in str(failure.value)
    request.assert_not_awaited()


@pytest.mark.parametrize("failure", ["cancel", "timeout", "malformed"])
async def test_lost_response_keeps_unknown_usage_without_retry(monkeypatch, failure):
    entered = asyncio.Event()

    async def lost_response(*args, **kwargs):
        entered.set()
        if failure == "cancel":
            await asyncio.Future()
        if failure == "timeout":
            raise ServiceError("Service connection failed or timed out.")
        return b"{"

    request = AsyncMock(side_effect=lost_response)
    monkeypatch.setattr(services, "_request", request)
    budget = Mock()
    engine = CharacterEngine(None, "key", "model", budget=budget)
    task = asyncio.create_task(engine.respond("캐릭터", [Turn("가", "12:00", "호출")]))
    await entered.wait()
    if failure == "cancel":
        task.cancel()
    with pytest.raises(asyncio.CancelledError if failure == "cancel" else ServiceError):
        await task
    budget.reserve.assert_called_once()
    budget.finish.assert_called_once_with(budget.reserve.return_value, None, None, None, None)
    budget.release.assert_not_called()
    request.assert_awaited_once()


async def test_worker_redirect_and_error_do_not_forward_tokens_or_reveal_bodies():
    requests = []

    async def handler(request):
        requests.append(request.path)
        if len(requests) == 1:
            raise web.HTTPTemporaryRedirect("/another-service")
        if request.path == "/health":
            return web.json_response({"status": "ok", "transcription": "redvoice-v2"})
        return web.Response(status=503, text="secret transcript")

    async with local_service(handler) as (url, session):
        client = WorkerClient(session, str(url), "private")
        with pytest.raises(ServiceError, match="HTTP 307"):
            await client.health()
        with pytest.raises(ServiceError, match="^Service returned HTTP 503\\.$"):
            await client.transcribe(b"\x00\x00")
    assert requests == ["/health", "/health", "/v2/transcribe"]


@pytest.mark.parametrize(
    ("rate", "channels", "frames", "accepted"),
    [
        (24_000, 1, 31 * 24_000, True),
        (8_000, 1, 120 * 8_000, True),
        (8_000, 1, 120 * 8_000 + 1, False),
        (7_999, 1, 1, False),
        (192_000, 2, 1, True),
        (192_001, 2, 1, False),
        # 표준 스테레오 PCM16 WAV는 헤더가 44바이트이고 프레임당 4바이트를 사용한다.
        (48_000, 2, (8 * 1024 * 1024 - 44) // 4, True),
        (48_000, 2, (8 * 1024 * 1024 - 44) // 4 + 1, False),
    ],
)
async def test_tts_wav_transport_limits(rate, channels, frames, accepted):
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as writer:
        writer.setparams((channels, 2, rate, 0, "NONE", "not compressed"))
        writer.writeframes(bytes(frames * channels * 2))
    audio = buffer.getvalue()

    async def handler(request):
        return web.Response(body=audio, content_type="audio/wav")

    async with local_service(handler) as (url, session):
        tts = WorkerClient(session, str(url), "tts-secret")
        reply = Reply("안녕", "neutral")
        if accepted:
            assert await tts.synthesize(reply) == audio
        else:
            with pytest.raises(ServiceError):
                await tts.synthesize(reply)


async def test_chunked_wav_enforces_body_limit(monkeypatch):
    monkeypatch.setattr(services, "MAX_WAV_BYTES", 128)

    async def handler(request):
        response = web.StreamResponse(headers={"Content-Type": "audio/wav"})
        await response.prepare(request)
        await response.write(b"x" * 80)
        await response.write(b"x" * 80)
        await response.write_eof()
        return response

    async with local_service(handler) as (url, session):
        client = WorkerClient(session, str(url), "private")
        with pytest.raises(ServiceError, match="size limit"):
            await client.synthesize(Reply("안녕", "happy"))


@pytest.mark.parametrize(
    ("data", "media_type", "method"),
    [
        (b"invalid wave", "audio/wav", "synthesize"),
        (services._wav(b"\x00\x00" * 32)[:-2], "audio/wav", "synthesize"),
        (b"no JSON", "application/json", "transcribe"),
        (b'{"text": 7}', "application/json", "transcribe"),
        (b'{"text": "ok"}', "text/html", "transcribe"),
        (json.dumps({"text": "x" * 401}).encode(), "application/json", "transcribe"),
    ],
)
async def test_worker_rejects_invalid_responses(data, media_type, method):
    async def handler(request):
        if request.path == "/health":
            return web.json_response({"status": "ok", "transcription": "redvoice-v2"})
        return web.Response(body=data, content_type=media_type)

    async with local_service(handler) as (url, session):
        client = WorkerClient(session, str(url), "private")
        with pytest.raises(ServiceError):
            if method == "synthesize":
                await client.synthesize(Reply("안녕", "neutral"))
            else:
                await client.transcribe(b"\x00\x00")


@pytest.mark.parametrize("pcm", [b"", b"x", b"x" * (services.MAX_PCM_BYTES + 2)])
async def test_rejects_invalid_pcm_before_network_io(pcm):
    client = WorkerClient(None, "http://127.0.0.1:8765", "private")
    with pytest.raises(ServiceError):
        await client.transcribe(pcm)


@pytest.mark.parametrize(
    "url", ["file:///tmp", "http://", "https://user:pass@worker", "http://worker?token=x"]
)
def test_worker_base_urls_cannot_carry_secrets(url):
    with pytest.raises(ServiceError):
        WorkerClient(None, url, "token")


@pytest.mark.parametrize("model", [" model", "model ", "model\n", "model name"])
def test_model_with_whitespace_is_rejected_before_network_io(model):
    with pytest.raises(ServiceError):
        CharacterEngine(None, "local-key", model)


@pytest.mark.parametrize(("field", "limit"), [("stt_token_file", 8183), ("tts_token_file", 4096)])
def test_worker_token_file_contract_is_checked_offline(tmp_path, field, limit):
    from redbot.cogs.voicechat import configure, settings

    settings.initialize(tmp_path)
    for relative in settings.CREDENTIAL_FILES.values():
        path = tmp_path / relative
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"example-value")
    token_file = tmp_path / settings.CREDENTIAL_FILES[field]
    check = ["--directory", str(tmp_path), "check"]
    for ending in (b"", b"\n", b"\r\n"):
        token_file.write_bytes(b"x" * limit + ending)
        assert configure.main(check) == 0
    for invalid in (b"x" * (limit + 1), b"x\n\n", b"x\r", b"\xef\xbb\xbfx", b"x y"):
        token_file.write_bytes(invalid)
        assert configure.main(check) == 1
