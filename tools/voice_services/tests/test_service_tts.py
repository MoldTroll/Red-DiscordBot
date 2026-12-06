"""한국어 TTS 워커의 설정, 모의 HTTP 합성 및 WAV 검증을 점검한다."""

import asyncio
import importlib.util
import io
import logging
import os
import struct
import sys
import tempfile
import threading
import unittest
import wave
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import service_tts as tts


ENV = {
    "VOICE_SERVICE_TOKEN": "test-token",
    "CLOVA_CLIENT_ID": "test-id",
    "CLOVA_CLIENT_SECRET": "test-secret",
}
AUTH = {"Authorization": "Bearer test-token"}
STREAM_AUTH = {**AUTH, "Accept": "application/vnd.redvoice.pcm-v1"}
UTTERANCE = {"text": "안녕하세요", "tone": "neutral"}


def audio(frames=3, width=2):
    stream = io.BytesIO()
    with wave.open(stream, "wb") as wav:
        wav.setparams((1, width, 24000, 0, "NONE", "not compressed"))
        wav.writeframes(bytes(frames * width))
    return stream.getvalue()


def credential_files(directory):
    settings = {}
    for name, value in ENV.items():
        path = Path(directory, name)
        path.write_bytes(value.encode("ascii"))
        settings[f"{name}_FILE"] = str(path)
    return settings


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.files = credential_files(self.enterContext(tempfile.TemporaryDirectory()))

    def test_secret_files_and_line_endings(self):
        path = Path(self.files["VOICE_SERVICE_TOKEN_FILE"])
        for ending in (b"", b"\n", b"\r\n"):
            with self.subTest(ending=ending), patch.dict(os.environ, self.files, clear=True):
                path.write_bytes(b"mock-token" + ending)
                self.assertEqual(tts.Config.from_env().token, "mock-token")
        for invalid in (
            b"",
            b"\r",
            b"mock token",
            b"mock\nsecond",
            b"mock\n\n",
            b"\xff",
            b"x" * 4097,
        ):
            path.write_bytes(invalid)
            with self.subTest(size=len(invalid)), patch.dict(os.environ, self.files, clear=True):
                with self.assertRaisesRegex(ValueError, "VOICE_SERVICE_TOKEN_FILE"):
                    tts.Config.from_env()

    def test_cli_checks_files_without_loading_backend_or_binding_port(self):
        config = {
            "TTS_BACKEND": "qwen",
            "VOICE_SERVICE_TOKEN_FILE": self.files["VOICE_SERVICE_TOKEN_FILE"],
        }
        with patch.dict(os.environ, config, clear=True), patch.object(
            sys, "argv", ["service_tts.py", "--check-config"]
        ):
            with patch.object(tts, "create_app") as create, patch("builtins.print") as output:
                tts.main()
                create.assert_not_called()
                output.assert_called_once_with("TTS 설정을 확인했습니다.")

    def test_read_error_and_raw_setting_never_disclose_a_value_or_path(self):
        for updates in (
            {"VOICE_SERVICE_TOKEN_FILE": str(Path(self.files["VOICE_SERVICE_TOKEN_FILE"]).parent)},
            {"VOICE_SERVICE_TOKEN_FILE": self.files["VOICE_SERVICE_TOKEN_FILE"] + "-missing"},
            {"VOICE_SERVICE_TOKEN": "legacy-private-marker"},
            {"VOICE_SERVICE_TOKEN": "legacy-private-marker", "VOICE_SERVICE_TOKEN_FILE": ""},
        ):
            with self.subTest(names=list(updates)), patch.dict(
                os.environ, {**self.files, **updates}, clear=True
            ):
                with self.assertRaisesRegex(ValueError, "VOICE_SERVICE_TOKEN_FILE") as error:
                    tts.Config.from_env()
                self.assertNotIn("legacy-private-marker", str(error.exception))
                self.assertNotIn(self.files["VOICE_SERVICE_TOKEN_FILE"], str(error.exception))

    def test_defaults_and_secret_representation(self):
        with patch.dict(os.environ, self.files, clear=True):
            config = tts.Config.from_env()
        self.assertEqual(
            (config.host, config.port, config.backend, config.speaker),
            ("127.0.0.1", 8766, "clova", "vara"),
        )
        self.assertFalse(any(secret in repr(config) for secret in ENV.values()))

    def test_reject_incomplete_or_incompatible_settings(self):
        for key, value in (
            ("VOICE_SERVICE_TOKEN_FILE", ""),
            ("CLOVA_CLIENT_SECRET_FILE", ""),
            ("CLOVA_SPEAKER", "nara"),
            ("VOICE_PORT", "65536"),
            ("TTS_MAX_REQUESTS_PER_MINUTE", "0"),
            ("TTS_TIMEOUT_SECONDS", "x"),
        ):
            with self.subTest(key=key), patch.dict(
                os.environ, {**self.files, key: value}, clear=True
            ):
                with self.assertRaises(ValueError):
                    tts.Config.from_env()
        with patch.dict(
            os.environ,
            {
                "VOICE_SERVICE_TOKEN_FILE": self.files["VOICE_SERVICE_TOKEN_FILE"],
                "TTS_BACKEND": "qwen",
            },
            clear=True,
        ):
            config = tts.Config.from_env()
            self.assertEqual((config.backend, config.speaker), ("qwen", "Sohee"))

    def test_qwen_speaker_allowlist_is_independent_of_clova(self):
        env = {**self.files, "TTS_BACKEND": "qwen", "CLOVA_SPEAKER": "invalid"}
        with patch.dict(os.environ, env, clear=True):
            for speaker in tts.QWEN_SPEAKERS:
                with self.subTest(speaker=speaker):
                    os.environ["TTS_QWEN_SPEAKER"] = speaker
                    self.assertEqual(tts.Config.from_env().speaker, speaker)
            for speaker in ("", "sohee", "Ryan ", "vara", "../private-marker"):
                with self.subTest(speaker=speaker):
                    os.environ["TTS_QWEN_SPEAKER"] = speaker
                    with self.assertRaisesRegex(ValueError, "TTS_QWEN_SPEAKER") as error:
                        tts.Config.from_env()
                    self.assertNotIn("private-marker", str(error.exception))
        with patch.dict(os.environ, {**self.files, "TTS_QWEN_SPEAKER": "invalid"}, clear=True):
            self.assertEqual(tts.Config.from_env().speaker, "vara")

    def test_character_checks_local_profile_without_loading_gpu(self):
        env = {
            "TTS_BACKEND": "qwen-character",
            "TTS_QWEN_SPEAKER": "invalid",
            "VOICE_SERVICE_TOKEN_FILE": self.files["VOICE_SERVICE_TOKEN_FILE"],
        }
        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(sys, "argv", ["service_tts.py", "--check-config"]),
            patch.object(tts, "character_module") as module,
            patch.object(tts, "load_qwen_model") as load,
        ):
            for invalid in ("", "../private-marker", "a" * 31, "A" * 32, "a" * 32 + "\n"):
                os.environ["TTS_QWEN_CHARACTER"] = invalid
                with self.assertRaisesRegex(ValueError, "TTS_QWEN_CHARACTER") as err:
                    tts.Config.from_env()
                self.assertNotIn("private-marker", str(err.exception))
            module.assert_not_called()
            os.environ["TTS_QWEN_CHARACTER"] = "0f" * 16
            self.assertEqual(tts.Config.from_env().speaker, "0f" * 16)
            check = module.return_value.load_profile
            check.side_effect = ValueError("missing profile")
            with self.assertRaisesRegex(SystemExit, "missing profile"):
                tts.main()
            check.assert_called_once_with("0f" * 16)
            load.assert_not_called()

    def test_piper_checks_speakers_and_assets_without_loading_models(self):
        env = {
            "TTS_BACKEND": "piper",
            "TTS_QWEN_SPEAKER": "invalid",
            "VOICE_SERVICE_TOKEN_FILE": self.files["VOICE_SERVICE_TOKEN_FILE"],
        }
        piper = tts.piper_module()
        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(sys, "argv", ["service_tts.py", "--check-config"]),
            patch.object(piper, "check_assets", side_effect=ValueError("missing")) as check,
            patch.object(piper, "PiperBackend") as backend,
        ):
            self.assertEqual(tts.Config.from_env().speaker, "nangdok")
            for speaker in ("nangdok", "seungwoo", "joyjjang", "seungchul", "소라", "지우"):
                os.environ["TTS_PIPER_SPEAKER"] = speaker
                self.assertEqual(tts.Config.from_env().speaker, speaker)
            with self.assertRaisesRegex(SystemExit, "missing"):
                tts.main()
            check.assert_called_once_with()
            backend.assert_not_called()
            for speaker in ("", "Sohee", "../private-marker"):
                os.environ["TTS_PIPER_SPEAKER"] = speaker
                with self.assertRaisesRegex(ValueError, "TTS_PIPER_SPEAKER") as error:
                    tts.Config.from_env()
                self.assertNotIn("private-marker", str(error.exception))


class WorkerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        files = credential_files(self.enterContext(tempfile.TemporaryDirectory()))
        with patch.dict(os.environ, files, clear=True):
            self.config = tts.Config.from_env()
        self.calls = []
        self.response_status = 200
        self.response_body = audio()
        self.response_headers = {}
        self.redirects = 0
        self.provider_gate = None

        async def provider(request):
            if self.provider_gate is not None:
                await self.provider_gate.wait()
            self.calls.append((dict(await request.post()), request.headers, request.content_type))
            return web.Response(
                status=self.response_status, body=self.response_body, headers=self.response_headers
            )

        app = web.Application()
        app.router.add_post("/mock-tts", provider)

        async def redirect_target(request):
            self.redirects += 1
            return web.Response(body=audio())

        app.router.add_route("*", "/redirect-target", redirect_target)
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        self.enterContext(
            patch.object(tts.ClovaBackend, "endpoint", str(server.make_url("/mock-tts")))
        )
        self.client = await self.start_worker(self.config)

    async def start_worker(self, config, backend=None):
        client = TestClient(TestServer(tts.create_app(config, backend)))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        return client

    async def test_health_and_synthesis_require_bearer(self):
        for headers in (
            {},
            {"Authorization": "Bearer wrong"},
            {"Authorization": "Basic test-token"},
        ):
            async with self.client.get("/health", headers=headers) as result:
                self.assertEqual(result.status, 401)
            async with self.client.post("/synthesize", headers=headers, json=UTTERANCE) as result:
                self.assertEqual(result.status, 401)
        async with self.client.get("/health", headers=AUTH) as result:
            self.assertEqual(result.status, 200)
            self.assertEqual((await result.json())["status"], "ok")
        self.assertFalse(self.calls)

    async def test_qwen_uses_configured_speaker_for_wav_and_stream(self):
        model = Mock()
        model.generate_custom_voice.return_value = ([[0]], 24000)

        def generate(**kwargs):
            yield [0], 24000, {}

        def load(backend):
            backend.model = model
            backend.stream = backend._stream

        model.generate_custom_voice_streaming.side_effect = generate
        config = replace(self.config, backend="qwen", speaker="Ono_Anna")
        with patch.object(tts.QwenBackend, "load", load):
            client = await self.start_worker(config)
        with patch.object(tts.QwenBackend, "_pcm", return_value=bytes(2)):
            async with client.post(
                "/synthesize", json={**UTTERANCE, "speaker": "Sohee"}, headers=AUTH
            ) as result:
                self.assertEqual(result.status, 400)
            for headers, method in (
                (AUTH, model.generate_custom_voice),
                (STREAM_AUTH, model.generate_custom_voice_streaming),
            ):
                async with client.post("/synthesize", json=UTTERANCE, headers=headers) as result:
                    self.assertEqual(result.status, 200)
                    await result.read()
                method.assert_called_once()
                self.assertEqual(method.call_args.kwargs["speaker"], "Ono_Anna")
                self.assertEqual(method.call_args.kwargs["language"], "Korean")

    async def test_character_is_worker_wide_and_negotiates_stream_or_wav(self):
        config = replace(self.config, backend="qwen-character", speaker="b" * 32)
        with patch.object(tts, "QwenCharacterBackend") as factory:
            client = await self.start_worker(config)
        factory.assert_called_once_with(config.speaker)
        backend = factory.return_value
        backend.load.assert_called_once_with()
        for key in ("instruct", "ref_audio", "character"):
            async with client.post(
                "/synthesize", json={**UTTERANCE, key: "override"}, headers=AUTH
            ) as result:
                self.assertEqual(result.status, 400)
        backend.stream.return_value = [b"ab"]
        async with client.post("/synthesize", json=UTTERANCE, headers=STREAM_AUTH) as result:
            self.assertEqual(result.content_type, tts.PCM_MEDIA_TYPE)
            self.assertEqual(await result.read(), b"\0\0\0\x02ab\0\0\0\0")
        backend.stream = None
        backend.synthesize.return_value = audio()
        async with client.post("/synthesize", json=UTTERANCE, headers=STREAM_AUTH) as result:
            self.assertEqual(result.content_type, "audio/wav")
            self.assertEqual(await result.read(), audio())
        backend.synthesize.assert_called_once_with(UTTERANCE["text"], "neutral")
        self.assertFalse(self.calls)

    async def test_piper_returns_wav_even_when_stream_requested(self):
        config = replace(self.config, backend="piper", speaker="소라")
        piper = tts.piper_module()
        with patch.object(piper, "PiperBackend") as factory:
            client = await self.start_worker(config)
        factory.assert_called_once_with("소라")
        backend = factory.return_value
        backend.load.assert_called_once_with()
        wav = tts.pcm16_wav(bytes(6), 22050)
        backend.synthesize.return_value = wav
        for tone in ("neutral", "happy", "sad", "angry"):
            payload = {**UTTERANCE, "tone": tone}
            async with client.post("/synthesize", json=payload, headers=STREAM_AUTH) as result:
                self.assertEqual(result.status, 200)
                self.assertEqual(result.content_type, "audio/wav")
                self.assertEqual(await result.read(), wav)
            backend.synthesize.assert_called_with(UTTERANCE["text"], tone)
        for exception, expected in ((piper.UnpronounceableText, 400), (ValueError, 502)):
            backend.synthesize.side_effect = exception("private-marker")
            async with client.post("/synthesize", json=UTTERANCE, headers=AUTH) as result:
                self.assertEqual(result.status, expected)
                self.assertNotIn("private-marker", await result.text())
        self.assertFalse(self.calls)

    async def test_four_premium_forms_and_binary_wav(self):
        for tone, number in (("neutral", "0"), ("happy", "2"), ("sad", "1"), ("angry", "3")):
            async with self.client.post(
                "/synthesize", headers=AUTH, json={"text": " 안녕 & 반가워요! ", "tone": tone}
            ) as result:
                self.assertEqual(result.status, 200)
                self.assertEqual(result.content_type, "audio/wav")
                self.assertEqual(await result.read(), self.response_body)
            form, headers, content_type = self.calls[-1]
            self.assertEqual(content_type, "application/x-www-form-urlencoded")
            self.assertEqual(headers["X-NCP-APIGW-API-KEY-ID"], ENV["CLOVA_CLIENT_ID"])
            self.assertEqual(headers["X-NCP-APIGW-API-KEY"], ENV["CLOVA_CLIENT_SECRET"])
            self.assertEqual(headers["Accept-Encoding"], "identity")
            self.assertNotIn("Authorization", headers)
            self.assertEqual(
                (
                    form["text"],
                    form["speaker"],
                    form["emotion"],
                    form["format"],
                    form["sampling-rate"],
                ),
                ("안녕 & 반가워요!", "vara", number, "wav", "24000"),
            )

    async def test_bad_request_never_reaches_provider(self):
        for payload in (
            [],
            {},
            {"text": "x"},
            {**UTTERANCE, "extra": 1},
            {**UTTERANCE, "tone": []},
            {**UTTERANCE, "tone": "LOUD"},
            {**UTTERANCE, "text": "  "},
            {**UTTERANCE, "text": "가" * 201},
        ):
            async with self.client.post("/synthesize", json=payload, headers=AUTH) as result:
                self.assertEqual(result.status, 400)
        for body, content_type, extra, status in (
            (b"{", "application/json", {}, 400),
            (b"{}", "text/plain", {}, 415),
            (b"{}", "application/json", {"Content-Encoding": "gzip"}, 415),
            (b" " * 8193, "application/json", {}, 413),
        ):
            async with self.client.post(
                "/synthesize", data=body, headers={**AUTH, "Content-Type": content_type, **extra}
            ) as result:
                self.assertEqual(result.status, status)
        self.assertFalse(self.calls)

    async def test_provider_failures_keep_private_data_out_of_response(self):
        submitted = "private-request-marker"
        provider_detail = "private-provider-marker"
        markers = [submitted, provider_detail, *ENV.values()]
        self.response_body = provider_detail.encode()
        log = io.StringIO()
        handler = logging.StreamHandler(log)
        logger = logging.getLogger()
        logger.addHandler(handler)
        self.addCleanup(logger.removeHandler, handler)
        for provider, expected in (
            (429, 503),
            (503, 503),
            (401, 502),
            (500, 502),
            (307, 502),
            (200, 502),
        ):
            self.response_status = provider
            self.response_headers = {"Location": "/redirect-target"}
            async with self.client.post(
                "/synthesize", json={**UTTERANCE, "text": submitted}, headers=AUTH
            ) as result:
                self.assertEqual(result.status, expected)
                body = await result.read()
                for marker in markers:
                    self.assertNotIn(marker.encode(), body)
        for marker in markers:
            self.assertNotIn(marker, log.getvalue())
        self.assertEqual(self.redirects, 0)

    async def test_wav_validation_and_playback_limits(self):
        for frames, width, status in (
            (31 * 24000, 2, 200),
            (120 * 24000, 2, 200),
            (120 * 24000 + 1, 2, 502),
            (3, 1, 502),
            (0, 2, 502),
        ):
            self.response_body = audio(frames, width)
            async with self.client.post("/synthesize", json=UTTERANCE, headers=AUTH) as result:
                self.assertEqual(result.status, status)
                if status == 200:
                    with wave.open(io.BytesIO(await result.read()), "rb") as wav:
                        self.assertEqual(
                            (wav.getnframes(), wav.getframerate(), wav.getsampwidth()),
                            (frames, 24000, 2),
                        )
        self.response_body = audio()[:-1]
        async with self.client.post("/synthesize", json=UTTERANCE, headers=AUTH) as result:
            self.assertEqual(result.status, 502)

    async def test_response_limit_also_applies_to_chunked_audio(self):
        async def chunked(request):
            response = web.StreamResponse()
            await response.prepare(request)
            await response.write(self.response_body[:24])
            await response.write(self.response_body[24:])
            return response

        upstream = web.Application()
        upstream.router.add_post("/tts", chunked)
        async with TestServer(upstream) as server:
            endpoint = patch.object(tts.ClovaBackend, "endpoint", str(server.make_url("/tts")))
            with endpoint, patch.object(tts, "MAX_AUDIO_BYTES", len(self.response_body) - 1):
                async with self.client.post("/synthesize", json=UTTERANCE, headers=AUTH) as result:
                    self.assertEqual(result.status, 502)

    async def test_slow_clova_returns_gateway_timeout(self):
        self.provider_gate = asyncio.Event()
        client = await self.start_worker(replace(self.config, timeout=1))
        try:
            async with client.post("/synthesize", json=UTTERANCE, headers=AUTH) as result:
                self.assertEqual(result.status, 504)
        finally:
            self.provider_gate.set()

    async def test_shared_rate_limit(self):
        client = await self.start_worker(replace(self.config, rate_limit=1))
        async with client.post("/synthesize", json=UTTERANCE, headers=AUTH) as result:
            self.assertEqual(result.status, 200)
        async with client.post("/synthesize", json=UTTERANCE, headers=AUTH) as result:
            self.assertEqual(result.status, 429)
            self.assertGreater(int(result.headers["Retry-After"]), 0)
        self.assertEqual(len(self.calls), 1)

    async def test_stream_requires_explicit_accept_and_a_local_stream_backend(self):
        backend = Mock()
        backend.synthesize.return_value = audio()
        local = await self.start_worker(replace(self.config, backend="qwen"), backend)
        for accept in ("*/*", "audio/wav", STREAM_AUTH["Accept"] + ";q=0"):
            async with local.post(
                "/synthesize", json=UTTERANCE, headers={**AUTH, "Accept": accept}
            ) as result:
                self.assertEqual(result.content_type, "audio/wav")
                self.assertEqual(await result.read(), audio())
        backend.stream.assert_not_called()
        backend.stream = None
        for client in (local, self.client):
            async with client.post("/synthesize", json=UTTERANCE, headers=STREAM_AUTH) as result:
                self.assertEqual(result.content_type, "audio/wav")
                self.assertEqual(await result.read(), audio())

    async def test_stream_accepts_separate_and_combined_media_types(self):
        backend = Mock()
        backend.stream.return_value = [b"ab"]
        local = await self.start_worker(replace(self.config, backend="qwen"), backend)
        pcm = STREAM_AUTH["Accept"]
        wav = "audio/wav;q=0.9"
        for accept in ((pcm, wav), (wav, pcm), (f"{pcm}, {wav}",)):
            headers = [*AUTH.items(), *(("Accept", media) for media in accept)]
            async with local.post("/synthesize", json=UTTERANCE, headers=headers) as result:
                self.assertEqual(result.content_type, pcm)
                self.assertEqual(await result.read(), struct.pack(">I", 2) + b"ab" + bytes(4))
        backend.synthesize.assert_not_called()

    async def test_stream_delivers_early_splits_large_blocks_and_shares_auth_and_quota(self):
        release = threading.Event()
        first = b"\x01\x80"
        second = b"\x00\x12" * 32769

        def stream(text, tone):
            yield first
            if not release.wait(5):
                raise TimeoutError
            yield second

        backend = Mock()
        backend.stream.side_effect = stream
        client = await self.start_worker(
            replace(self.config, backend="qwen", rate_limit=1), backend
        )
        async with client.post(
            "/synthesize", json=UTTERANCE, headers={"Accept": STREAM_AUTH["Accept"]}
        ) as result:
            self.assertEqual(result.status, 401)
        backend.stream.assert_not_called()
        try:
            async with client.post("/synthesize", json=UTTERANCE, headers=STREAM_AUTH) as result:
                self.assertEqual(result.status, 200)
                self.assertEqual(result.content_type, STREAM_AUTH["Accept"])
                self.assertEqual(await result.content.readexactly(6), struct.pack(">I", 2) + first)
                async with client.post("/synthesize", json=UTTERANCE, headers=AUTH) as busy:
                    self.assertEqual(busy.status, 429)
                    self.assertEqual(busy.headers["Retry-After"], "1")
                release.set()
                self.assertEqual(
                    await result.content.read(),
                    struct.pack(">I", 65536)
                    + second[:-2]
                    + struct.pack(">I", 2)
                    + second[-2:]
                    + bytes(4),
                )
        finally:
            release.set()
        async with client.post("/synthesize", json=UTTERANCE, headers=AUTH) as limited:
            self.assertEqual(limited.status, 429)
        backend.stream.assert_called_once_with(UTTERANCE["text"], UTTERANCE["tone"])
        backend.synthesize.assert_not_called()

    async def test_stream_rejects_invalid_audio_and_omits_completion_on_late_failure(self):
        backend = Mock()
        client = await self.start_worker(replace(self.config, backend="qwen"), backend)
        for blocks in ([], [b""], [b"x"], ["xy"], [bytes(48000 * 120 + 2)]):
            backend.stream.return_value = iter(blocks)
            async with client.post("/synthesize", json=UTTERANCE, headers=STREAM_AUTH) as result:
                self.assertEqual(result.status, 502)
                self.assertEqual(await result.json(), {"error": "Synthesis failed"})

        def fails(text, tone):
            yield b"\x02\x03"
            raise RuntimeError(text + " private marker")

        backend.stream.side_effect = fails
        async with client.post("/synthesize", json=UTTERANCE, headers=STREAM_AUTH) as result:
            self.assertEqual(await result.read(), struct.pack(">I", 2) + b"\x02\x03")
        # 두 블록과 마지막 길이 표식을 포함하면 16바이트다.
        backend.stream.side_effect = lambda *_: iter([b"\x02\x03"] * 2)
        with patch.object(tts, "MAX_AUDIO_BYTES", 15):
            async with client.post("/synthesize", json=UTTERANCE, headers=STREAM_AUTH) as result:
                self.assertEqual(await result.read(), struct.pack(">I", 2) + b"\x02\x03")

    async def test_stream_timeout_keeps_slot_until_generator_closes(self):
        for started in (False, True):
            with self.subTest(started=started):
                release, closed = threading.Event(), threading.Event()

                def slow(text, tone):
                    try:
                        if started:
                            yield b"ab"
                        release.wait(5)
                        yield b"cd"
                    finally:
                        closed.set()

                backend = Mock()
                backend.stream.side_effect = slow
                client = await self.start_worker(
                    replace(self.config, backend="qwen", timeout=1), backend
                )
                try:
                    async with client.post(
                        "/synthesize", json=UTTERANCE, headers=STREAM_AUTH
                    ) as result:
                        if started:
                            self.assertEqual(await result.read(), struct.pack(">I", 2) + b"ab")
                        else:
                            self.assertEqual(result.status, 504)
                    async with client.post("/synthesize", json=UTTERANCE, headers=AUTH) as busy:
                        self.assertEqual(busy.status, 429)
                    self.assertFalse(closed.is_set())
                finally:
                    release.set()
                self.assertTrue(await asyncio.to_thread(closed.wait, 2))

    async def test_stream_disconnect_unblocks_bounded_producer_and_releases_gpu(self):
        filled, closed = threading.Event(), threading.Event()
        produced = []

        def stream(text, tone):
            try:
                for i in range(100):
                    produced.append(i)
                    if i == 3:
                        filled.set()
                    yield b"ab"
            finally:
                closed.set()

        write = web.StreamResponse.write

        async def stalled(response, data):
            await write(response, data)
            await asyncio.Future()

        backend = Mock()
        backend.stream.side_effect = stream
        backend.synthesize.return_value = audio()
        client = await self.start_worker(replace(self.config, backend="qwen"), backend)
        with patch.object(web.StreamResponse, "write", stalled):
            async with client.post("/synthesize", json=UTTERANCE, headers=STREAM_AUTH) as result:
                self.assertEqual(await result.content.readexactly(6), struct.pack(">I", 2) + b"ab")
                self.assertTrue(await asyncio.to_thread(filled.wait, 2))
                result.close()
            self.assertTrue(await asyncio.to_thread(closed.wait, 2))
        self.assertEqual(produced, [0, 1, 2, 3])
        async with asyncio.timeout(3):
            while True:
                async with client.post("/synthesize", json=UTTERANCE, headers=AUTH) as result:
                    if result.status != 429:
                        self.assertEqual(await result.read(), audio())
                        break
                await asyncio.sleep(0.01)

    async def test_qwen_timeout_keeps_the_single_slot_until_inference_finishes(self):
        release = threading.Event()
        started = threading.Event()
        wav = audio()

        def slow_model(text, tone):
            started.set()
            release.wait(5)
            return wav

        backend = Mock()
        backend.synthesize.side_effect = slow_model
        client = await self.start_worker(replace(self.config, backend="qwen", timeout=1), backend)
        backend.load.assert_called_once_with()
        pending = asyncio.ensure_future(client.post("/synthesize", json=UTTERANCE, headers=AUTH))
        try:
            self.assertTrue(await asyncio.to_thread(started.wait, 2))
            async with client.post("/synthesize", json=UTTERANCE, headers=AUTH) as result:
                self.assertEqual(result.status, 429)
            async with await pending as result:
                self.assertEqual(result.status, 504)
            async with client.get("/health", headers=AUTH) as result:
                self.assertEqual(result.status, 200)
            async with client.post("/synthesize", json=UTTERANCE, headers=AUTH) as result:
                self.assertEqual(result.status, 429)
        finally:
            release.set()
        async with asyncio.timeout(3):
            while True:
                async with client.post("/synthesize", json=UTTERANCE, headers=AUTH) as result:
                    if result.status != 429:
                        self.assertEqual(result.status, 200)
                        self.assertEqual(await result.read(), wav)
                        break
                await asyncio.sleep(0.01)
        self.assertFalse(self.calls)


class LocalModelLoadingTests(unittest.TestCase):
    def test_pinned_snapshot_online_and_offline(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for filename in tts.QWEN_FILES:
            path = folder / filename
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()

        hub, qwen, torch = Mock(), Mock(), Mock()
        hub.snapshot_download.return_value = str(folder)
        packages = {"huggingface_hub": hub, "qwen_tts": qwen, "torch": torch}
        with (
            patch.object(tts, "__file__", str(folder / "service_tts.py")),
            patch.dict(sys.modules, packages),
        ):
            for offline in (False, True):
                with self.subTest(offline=offline):
                    hub.constants.HF_HUB_OFFLINE = offline
                    backend = tts.QwenBackend()
                    backend.load()
                    hub.snapshot_download.assert_called_with(
                        repo_id="Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice",
                        revision="0c0e3051f131929182e2c023b9537f8b1c68adfe",
                        allow_patterns=list(tts.QWEN_FILES),
                        local_files_only=offline,
                    )
                    qwen.Qwen3TTSModel.from_pretrained.assert_called_with(
                        str(folder),
                        use_safetensors=True,
                        local_files_only=True,
                        trust_remote_code=False,
                        device_map="cuda:0",
                        dtype=torch.bfloat16,
                        attn_implementation="eager",
                    )
            (folder / "qwen-fast.enabled").touch()
            backend = tts.QwenBackend()
            backend.load(allow_fast=False)
            self.assertIsNone(backend.stream)
            qwen.reset_mock()
            (folder / "speech_tokenizer/model.safetensors").unlink()
            with self.assertRaisesRegex(RuntimeError, "캐시"):
                tts.QwenBackend().load()
            qwen.Qwen3TTSModel.from_pretrained.assert_not_called()

    def test_fast_mode_uses_the_same_snapshot_and_closes_the_one_block_probe(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name in (*tts.QWEN_FILES, "qwen-fast.enabled"):
            file = folder / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.touch()

        hub, qwen, torch, fast, predictor, talker = (Mock() for _ in range(6))
        packages = {
            "huggingface_hub": hub,
            "qwen_tts": qwen,
            "torch": torch,
            "faster_qwen3_tts": fast,
            "faster_qwen3_tts.predictor_graph": predictor,
            "faster_qwen3_tts.talker_graph": talker,
        }
        hub.constants.HF_HUB_OFFLINE = True
        hub.snapshot_download.return_value = str(folder)
        base = qwen.Qwen3TTSModel.from_pretrained.return_value
        graph_model = fast.FasterQwen3TTS.return_value
        closed = []

        def probe(**kwargs):
            graph_model.warmup.assert_called_once_with()
            self.assertEqual(kwargs["speaker"], "Ryan")
            try:
                yield [0.25], 24000, {}
                self.fail("The startup probe requested a second block")
            finally:
                closed.append(True)

        graph_model.generate_custom_voice_streaming.side_effect = probe
        backend = tts.QwenBackend("Ryan")
        self.assertIsNone(backend.stream)
        with (
            patch.object(tts, "__file__", str(folder / "service_tts.py")),
            patch.dict(sys.modules, packages),
            patch("importlib.metadata.version", return_value="0.3.2") as version,
            patch.object(backend, "_pcm", return_value=bytes(2)),
        ):
            backend.load()
        version.assert_called_once_with("faster-qwen3-tts")
        hub.snapshot_download.assert_called_once_with(
            repo_id=tts.QWEN_REPOSITORY,
            revision=tts.QWEN_REVISION,
            allow_patterns=list(tts.QWEN_FILES),
            local_files_only=True,
        )
        qwen.Qwen3TTSModel.from_pretrained.assert_called_once_with(
            str(folder),
            use_safetensors=True,
            local_files_only=True,
            trust_remote_code=False,
            device_map="cuda:0",
            dtype=torch.bfloat16,
            attn_implementation="sdpa",
        )
        decoder = base.model.talker.code_predictor
        config = base.model.config.talker_config
        predictor.PredictorGraph.assert_called_once_with(
            decoder, decoder.model.config, config.hidden_size, device="cuda:0"
        )
        talker.TalkerGraph.assert_called_once_with(
            base.model.talker.model, config, device="cuda:0", max_seq_len=2048
        )
        fast.FasterQwen3TTS.assert_called_once_with(
            base,
            predictor.PredictorGraph.return_value,
            talker.TalkerGraph.return_value,
            device="cuda:0",
        )
        self.assertEqual(closed, [True])
        self.assertEqual(backend.stream, backend._stream)

    def test_fast_mode_rejects_unverified_package_before_import(self):
        backend = tts.QwenBackend()
        with (
            patch("importlib.metadata.version", return_value="0.0.0"),
            patch.dict(sys.modules, {"faster_qwen3_tts": None}),
            self.assertRaisesRegex(RuntimeError, "faster-qwen3-tts 0.3.2"),
        ):
            backend._enable_fast()
        self.assertIsNone(backend.stream)


@unittest.skipUnless(importlib.util.find_spec("numpy"), "requires the optional local environment")
class LocalWaveTests(unittest.TestCase):
    def test_character_refuses_changed_tuning_before_loading_model(self):
        module = Mock()
        module.load_profile.return_value = {"pitch": -1, "speed": 1}
        with (
            patch.object(tts, "character_module", return_value=module),
            patch.object(tts, "load_qwen_model") as load,
            patch.dict(os.environ, REDVOICE_CHARACTER_TUNING="[-1,0.95]"),
        ):
            with self.assertRaisesRegex(ValueError, "캐릭터 설정"):
                tts.QwenCharacterBackend("a" * 32).load()
            load.assert_not_called()

    def test_character_reuses_unmodified_reference_and_prompt(self):
        import numpy as np

        ref = tts.pcm16_wav(struct.pack("<2h", -32768, 16384), 24000)
        module, model = Mock(), Mock()
        module.load_profile.return_value = {
            "text": "기준 대사",
            "pitch": 0,
            "speed": 1,
            "reference_bytes": ref,
        }
        backend = tts.QwenCharacterBackend("a" * 32)
        with (
            patch.dict(os.environ, REDVOICE_CHARACTER_TUNING="[0,1]"),
            patch.object(tts, "character_module", return_value=module),
            patch.object(tts, "load_qwen_model", return_value=model) as load,
        ):
            backend.load(allow_fast=False)
            load.assert_called_once_with(
                "Qwen/Qwen3-TTS-12Hz-1.7B-Base",
                "fd4b254389122332181a7c3db7f27e918eec64e3",
                fast=False,
            )
            self.assertIsNone(backend.stream)
            model.generate_voice_clone.return_value = ([[0]], 24000)
            for tone in tts.QWEN_INSTRUCTIONS:
                self.assertEqual(backend.synthesize("새 대사", tone), audio(frames=1))
                model.generate_voice_clone.assert_called_with(
                    text="새 대사",
                    language="Korean",
                    max_new_tokens=1024,
                    voice_clone_prompt=model.create_voice_clone_prompt.return_value,
                )
            module.adjust_audio.assert_not_called()
        module.load_profile.assert_called_once_with("a" * 32)
        model.create_voice_clone_prompt.assert_called_once()
        args = model.create_voice_clone_prompt.call_args.kwargs
        self.assertEqual(args["ref_text"], "기준 대사")
        self.assertFalse(args["x_vector_only_mode"])
        samples, rate = args["ref_audio"]
        self.assertEqual(rate, 24000)
        np.testing.assert_array_equal(samples, np.array([-1, 0.5], dtype=np.float32))

    def test_character_fast_stream_and_adjusted_wav(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (folder / "qwen-fast.enabled").touch()
        model, module = Mock(), Mock()
        model.generate_voice_clone.return_value = ([[0]], 24000)

        def enable_fast(backend):
            backend.stream = backend._stream

        def generate(**kwargs):
            yield [0], 24000, {}

        model.generate_voice_clone_streaming.side_effect = generate
        with (
            patch.object(tts, "__file__", str(folder / "service_tts.py")),
            patch.object(tts, "character_module", return_value=module),
            patch.object(tts, "load_qwen_model", return_value=model),
            patch.object(tts.QwenBackend, "_enable_fast", enable_fast),
        ):
            profile = {"pitch": 0, "speed": 1, "reference_bytes": audio(), "text": "기준 대사"}
            module.load_profile.return_value = profile
            backend = tts.QwenCharacterBackend("a" * 32)
            backend.load()
            self.assertEqual(list(backend.stream("새 대사", "sad")), [bytes(2)])
            model.generate_voice_clone_streaming.assert_called_once_with(
                text="새 대사",
                language="Korean",
                chunk_size=4,
                max_new_tokens=1024,
                voice_clone_prompt=model.create_voice_clone_prompt.return_value,
                instruct=tts.QWEN_INSTRUCTIONS["sad"],
            )
            for adjustment in ({"pitch": -1}, {"speed": 0.95}):
                module.load_profile.return_value = {**profile, **adjustment}
                backend = tts.QwenCharacterBackend("b" * 32)
                backend.load()
                self.assertIsNone(backend.stream)
                self.assertEqual(
                    backend.synthesize("새 대사", "neutral"), module.adjust_audio.return_value
                )
                self.assertNotIn("instruct", model.generate_voice_clone.call_args.kwargs)
                module.adjust_audio.assert_called_with(audio(frames=1), {**profile, **adjustment})

    def test_qwen_stream_converts_and_closes_model_generator_on_cancel(self):
        backend = tts.QwenBackend()
        backend.model = Mock()
        closed = []

        def generate(**kwargs):
            try:
                yield [-1.2, 0.5, 1.2], 24000, {}
                self.fail("Generation continued after cancellation")
            finally:
                closed.append(True)

        backend.model.generate_custom_voice_streaming.side_effect = generate
        blocks = backend._stream("합성", "sad")
        self.assertEqual(next(blocks), struct.pack("<3h", -32768, 16384, 32767))
        blocks.close()
        self.assertEqual(closed, [True])
        backend.model.generate_custom_voice_streaming.assert_called_once_with(
            text="합성",
            language="Korean",
            speaker="Sohee",
            instruct=tts.QWEN_INSTRUCTIONS["sad"],
            max_new_tokens=1024,
            chunk_size=4,
        )

    def test_qwen_stream_rejects_changed_rate_nonfinite_and_malformed_samples(self):
        backend = tts.QwenBackend()
        backend.model = Mock()
        cases = (
            ([0.2], 22050),
            ([float("nan")], 24000),
            ([float("inf")], 24000),
            ([], 24000),
            ([[0.2]], 24000),
        )
        for samples, rate in cases:
            with self.subTest(rate=rate, samples=samples):
                closed = []

                def generate(**kwargs):
                    try:
                        yield [0.25], 24000, {}
                        yield samples, rate, {}
                    finally:
                        closed.append(True)

                backend.model.generate_custom_voice_streaming.side_effect = generate
                blocks = backend._stream("합성", "neutral")
                self.assertEqual(next(blocks), struct.pack("<h", 8192))
                with self.assertRaises(ValueError):
                    next(blocks)
                self.assertEqual(closed, [True])

    def test_sohee_instructions_and_pcm16_range(self):
        import numpy as np

        backend = tts.QwenBackend()
        backend.model = Mock()
        samples = np.array([-1.2, -0.5, 0, 0.5, 1.2], dtype=np.float32)
        backend.model.generate_custom_voice.return_value = ([samples], 24000)
        instructions = set()
        for tone in ("neutral", "happy", "sad", "angry"):
            data = backend.synthesize("합성", tone)
            arguments = backend.model.generate_custom_voice.call_args.kwargs
            self.assertEqual(
                (arguments["text"], arguments["language"], arguments["speaker"]),
                ("합성", "Korean", "Sohee"),
            )
            instructions.add(arguments["instruct"])
            with wave.open(io.BytesIO(data), "rb") as wav:
                self.assertEqual(
                    (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()), (1, 2, 24000)
                )
                self.assertEqual(
                    struct.unpack("<5h", wav.readframes(5)), (-32768, -16384, 0, 16384, 32767)
                )
        self.assertEqual(len(instructions), 4)


if __name__ == "__main__":
    unittest.main()
