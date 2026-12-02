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
            self.assertEqual(tts.Config.from_env().backend, "qwen")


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
        with patch.dict(sys.modules, packages):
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
            qwen.reset_mock()
            (folder / "speech_tokenizer/model.safetensors").unlink()
            with self.assertRaisesRegex(RuntimeError, "캐시"):
                tts.QwenBackend().load()
            qwen.Qwen3TTSModel.from_pretrained.assert_not_called()


@unittest.skipUnless(importlib.util.find_spec("numpy"), "requires the optional local environment")
class LocalWaveTests(unittest.TestCase):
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
