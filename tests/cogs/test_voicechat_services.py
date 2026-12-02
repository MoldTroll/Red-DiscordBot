import io
import json
import wave
from contextlib import asynccontextmanager
from unittest.mock import Mock

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer
import pytest

from redbot.cogs.voicechat import services
from redbot.cogs.voicechat.services import CharacterEngine, Reply, ServiceError, Turn, WorkerClient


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
            return web.Response()
        if request.path.endswith("/transcribe"):
            assert request.content_type == "audio/wav"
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
        await stt.health()
        await tts.health()
        assert await stt.transcribe(pcm) == "안녕"
        assert await tts.synthesize(reply) == audio
        assert [call.kwargs["timeout"].total for call in http.call_args_list] == [5, 5, 30, 75]
    assert captured == [
        ("GET", "/stt/health", "Bearer stt-secret"),
        ("GET", "/tts/health", "Bearer tts-secret"),
        ("POST", "/stt/transcribe", "Bearer stt-secret"),
        ("POST", "/tts/synthesize", "Bearer tts-secret"),
    ]


def model_response(reply, *, status="completed", part_type="output_text"):
    return {
        "status": status,
        "output": [
            {"type": "reasoning"},
            {"type": "message", "content": [{"type": part_type, "text": json.dumps(reply)}]},
        ],
    }


async def test_character_engine_submits_one_bounded_text_request(monkeypatch):
    turns = [Turn("화자 1", f"12:00:{i:02}", f"전사 {i}") for i in range(25)]
    called = []

    async def handler(request):
        called.append((request.method, request.path))
        assert request.headers["Authorization"] == "Bearer cloud-secret"
        body = await request.json()
        assert body["model"] == "test-model"
        assert body["store"] is False
        assert body["max_output_tokens"] == services.MAX_OUTPUT_TOKENS
        assert "캐릭터 설정 예시" in body["instructions"]
        assert "전사" not in body["instructions"]
        assert json.loads(body["input"]) == [
            {"speaker": t.speaker, "timestamp": t.timestamp, "text": t.text} for t in turns[-20:]
        ]
        spec = body["text"]["format"]
        assert spec["type"] == "json_schema" and spec["strict"] is True
        assert set(spec["schema"]["properties"]["tone"]["enum"]) == set(services.TONES)
        return web.json_response(model_response({"text": "정말?", "tone": "neutral"}))

    async with local_service(handler) as (url, session):
        monkeypatch.setattr(services, "_RESPONSES_URL", url / "v1" / "responses")
        engine = CharacterEngine(session, "cloud-secret", "test-model")
        assert await engine.respond("캐릭터 설정 예시", turns) == Reply("정말?", "neutral")
    assert called == [("POST", "/v1/responses")]


@pytest.mark.parametrize(
    "result",
    [
        model_response({"text": "안녕", "tone": "unknown"}),
        model_response({"text": "안" * (services.MAX_REPLY_CHARS + 1), "tone": "happy"}),
        model_response({"text": "Hello world", "tone": "neutral"}),
        model_response({}, status="incomplete"),
        model_response({}, part_type="refusal"),
        {"status": "completed", "output": []},
    ],
)
async def test_invalid_model_output_fails_without_retry(monkeypatch, result):
    called = []

    async def handler(request):
        called.append(request.path)
        return web.json_response(result)

    async with local_service(handler) as (url, session):
        monkeypatch.setattr(services, "_RESPONSES_URL", url / "v1" / "responses")
        engine = CharacterEngine(session, "key", "model")
        with pytest.raises(ServiceError):
            await engine.respond("테스트 설정", [Turn("A", "12:00", "안녕")])
    assert called == ["/v1/responses"]


async def test_worker_redirect_and_error_do_not_forward_tokens_or_reveal_bodies():
    requests = []

    async def handler(request):
        requests.append(request.path)
        if request.path == "/health":
            raise web.HTTPTemporaryRedirect("/another-service")
        return web.Response(status=503, text="secret transcript")

    async with local_service(handler) as (url, session):
        client = WorkerClient(session, str(url), "private")
        with pytest.raises(ServiceError, match="HTTP 307"):
            await client.health()
        with pytest.raises(ServiceError, match="^Service returned HTTP 503\\.$"):
            await client.transcribe(b"\x00\x00")
    assert requests == ["/health", "/transcribe"]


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
