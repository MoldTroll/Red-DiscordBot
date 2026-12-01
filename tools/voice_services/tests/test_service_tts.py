"""Run with python -m unittest discover -s tools/voice_services/tests -p test_service_tts.py."""

import asyncio
import importlib.util
import io
import logging
import os
import struct
import sys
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


class ConfigTests(unittest.TestCase):
    def test_defaults_and_secret_representation(self):
        with patch.dict(os.environ, ENV, clear=True):
            config = tts.Config.from_env()
        self.assertEqual(
            (config.host, config.port, config.backend, config.speaker),
            ("127.0.0.1", 8766, "clova", "vara"),
        )
        self.assertFalse(any(secret in repr(config) for secret in ENV.values()))

    def test_reject_incomplete_or_incompatible_settings(self):
        for key, value in (
            ("VOICE_SERVICE_TOKEN", ""),
            ("CLOVA_CLIENT_SECRET", ""),
            ("CLOVA_SPEAKER", "nara"),
            ("VOICE_PORT", "65536"),
            ("TTS_MAX_REQUESTS_PER_MINUTE", "0"),
            ("TTS_TIMEOUT_SECONDS", "x"),
        ):
            with self.subTest(key=key), patch.dict(os.environ, {**ENV, key: value}, clear=True):
                with self.assertRaises(ValueError):
                    tts.Config.from_env()
        with patch.dict(
            os.environ, {"VOICE_SERVICE_TOKEN": "test-token", "TTS_BACKEND": "qwen"}, clear=True
        ):
            self.assertEqual(tts.Config.from_env().backend, "qwen")


class WorkerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        with patch.dict(os.environ, ENV, clear=True):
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
