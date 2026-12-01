"""Loopback HTTP contract for the standalone Korean STT worker."""

import asyncio
import io
import logging
import os
import threading
import unittest
import wave
from contextlib import ExitStack
from importlib.util import find_spec
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from service_stt import Config, create_app, load_transcriber


TOKEN = "stt-test-secret"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
WAV_HEADERS = {**AUTH, "Content-Type": "audio/wav"}
PCM = b"\x00\x20\x00\xe0" * 1600


def wav(pcm=PCM, *, rate=16000, channels=1, width=2):
    stream = io.BytesIO()
    with wave.open(stream, "wb") as writer:
        writer.setparams((channels, width, rate, 0, "NONE", "not compressed"))
        writer.writeframes(pcm)
    return stream.getvalue()


class TestSTTContract(unittest.IsolatedAsyncioTestCase):
    async def client(self, transcribe, **settings):
        config = Config(token=TOKEN, **settings)
        client = TestClient(TestServer(create_app(config, transcribe)))
        self.addAsyncCleanup(client.close)
        await client.start_server()
        return client

    async def test_bearer_token_required_on_both_routes(self):
        transcribe = Mock(return_value="다음")
        client = await self.client(transcribe)
        for method, path in (("GET", "/health"), ("POST", "/transcribe")):
            for credential in (None, "Basic abc", "Bearer wrong", "Bearer 잘못됨"):
                with self.subTest(path=path, credential=credential):
                    headers = {"Content-Type": "audio/wav"}
                    if credential:
                        headers["Authorization"] = credential
                    async with client.request(method, path, headers=headers) as response:
                        self.assertEqual(response.status, 401)
        async with client.get("/health", headers=AUTH) as response:
            self.assertEqual(response.status, 200)
        transcribe.assert_not_called()

    async def test_invalid_header_octets_rejected_before_the_handler(self):
        # The HTTP parser represents a non-UTF-8 header octet with surrogateescape.
        app = create_app(Config(token=TOKEN), Mock())
        request = Mock()
        request.headers.getall.return_value = ["Bearer \udcff"]
        with self.assertRaises(web.HTTPUnauthorized):
            await app.middlewares[0](request, None)

    async def test_mono_pcm_and_korean_transcript(self):
        transcribe = Mock(return_value="안녕하세요")
        client = await self.client(transcribe, max_seconds=1)
        pcm = PCM * 5  # Exactly the one-second limit, excluding the WAV header.
        async with client.post("/transcribe", headers=WAV_HEADERS, data=wav(pcm)) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(await response.json(), {"text": "안녕하세요"})
        transcribe.assert_called_once_with(pcm)

    async def test_digital_silence(self):
        transcribe = Mock(return_value="음성")
        client = await self.client(transcribe)
        async with client.post("/transcribe", headers=WAV_HEADERS, data=wav(bytes(6400))) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(await r.json(), {"text": ""})
        transcribe.assert_not_called()

    async def test_rejects_incompatible_audio_before_inference(self):
        transcribe = Mock()
        client = await self.client(transcribe, max_seconds=1)
        invalid = (
            ("wrong media type", wav(), "audio/mpeg", 415),
            ("malformed", b"broken", "audio/wav", 400),
            ("truncated PCM", wav()[:-2], "audio/wav", 400),
            ("stereo", wav(channels=2), "audio/wav", 400),
            ("sample rate", wav(rate=48000), "audio/wav", 400),
            ("sample width", wav(width=1), "audio/wav", 400),
            ("over one second", wav(PCM * 5 + b"\x00\x20"), "audio/wav", 413),
            ("exceeds envelope limit", b"x" * 100000, "audio/wav", 413),
        )
        for name, payload, media, status in invalid:
            with self.subTest(name=name):
                headers = {**AUTH, "Content-Type": media}
                async with client.post("/transcribe", headers=headers, data=payload) as response:
                    self.assertEqual(response.status, status)
        transcribe.assert_not_called()

    async def test_overlapping_requests_obey_limit_and_keep_speakers_separate(self):
        for limit in (1, 2):
            with self.subTest(limit=limit):
                started = asyncio.Event()
                release = threading.Event()
                loop = asyncio.get_running_loop()
                second_pcm = b"\x00\x10\x00\xf0" * 1600

                def recognize(pcm):
                    if pcm == PCM:
                        loop.call_soon_threadsafe(started.set)
                        if not release.wait(5):
                            raise RuntimeError("test inference timed out")
                        return "첫 번째"
                    if pcm == second_pcm:
                        return "두 번째"
                    raise ValueError("unexpected PCM")

                client = await self.client(recognize, max_concurrency=limit)
                first = asyncio.create_task(
                    client.post("/transcribe", headers=WAV_HEADERS, data=wav())
                )
                try:
                    await asyncio.wait_for(started.wait(), 3)
                    if limit == 1:
                        first.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await first
                    async with client.get("/health", headers=AUTH) as r:
                        self.assertEqual(r.status, 200)
                    async with client.post(
                        "/transcribe", headers=WAV_HEADERS, data=wav(second_pcm)
                    ) as r:
                        if limit == 1:
                            self.assertEqual(r.status, 503)
                            self.assertIn("Retry-After", r.headers)
                        else:
                            self.assertEqual(await r.json(), {"text": "두 번째"})
                finally:
                    release.set()
                if limit == 2:
                    async with await first as r:
                        self.assertEqual(await r.json(), {"text": "첫 번째"})

    async def test_failure_and_success_keep_sensitive_content_out_of_logs(self):
        raw_marker = b"sensitive-audio-x"
        transcript = "private transcript"
        model_error = "private model diagnostic"
        transcribe = Mock(side_effect=[RuntimeError(model_error), transcript])
        client = await self.client(transcribe)
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        logger = logging.getLogger()
        self.addCleanup(logger.setLevel, logger.level)
        self.addCleanup(logger.removeHandler, handler)
        logger.addHandler(handler)
        logger.setLevel(logging.DEBUG)
        payload = wav(raw_marker * 200)
        async with client.post("/transcribe", headers=WAV_HEADERS, data=payload) as response:
            self.assertEqual(response.status, 500)
            error_body = await response.text()
        async with client.post("/transcribe", headers=WAV_HEADERS, data=payload) as response:
            self.assertEqual(await response.json(), {"text": transcript})
        for secret in (TOKEN, raw_marker.decode(), transcript, model_error):
            self.assertNotIn(secret, stream.getvalue())
            self.assertNotIn(secret, error_body)


class TestSTTBackend(unittest.TestCase):
    def test_tokenizer_is_required_before_loading_a_local_model(self):
        env = {"VOICE_SERVICE_TOKEN": TOKEN, "STT_MODEL": "local-model"}
        with patch.dict(os.environ, env, clear=True):
            with patch.object(Path, "is_file", lambda p: p.name != "tokenizer.json"):
                with self.assertRaisesRegex(ValueError, "tokenizer.json"):
                    Config.from_env()

    def test_offline_korean_model_warmup_and_transcription(self):
        if find_spec("faster_whisper") is None:
            self.skipTest("Install requirements-stt.txt to test the standalone inference adapter")
        import faster_whisper
        import numpy as np
        from faster_whisper import vad

        model = Mock(supported_languages=["ko"])
        model.transcribe.side_effect = [
            (iter(()), None),
            (iter(SimpleNamespace(text=s) for s in (" 첫 ", " ", " 번째 ")), None),
        ]
        config = Config(
            token=TOKEN,
            model_path=Path("local-model"),
            device="cuda",
            compute_type="float16",
            cpu_threads=4,
            max_concurrency=2,
        )
        fw_logger = logging.getLogger("faster_whisper")
        self.addCleanup(setattr, fw_logger, "disabled", fw_logger.disabled)
        with ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ))
            constructor = stack.enter_context(
                patch.object(faster_whisper, "WhisperModel", return_value=model)
            )
            mock_vad = stack.enter_context(patch.object(vad, "get_speech_timestamps"))
            transcribe = load_transcriber(config)
            self.assertEqual(os.environ["HF_HUB_OFFLINE"], "1")
            constructor.assert_called_once_with(
                str(config.model_path),
                device="cuda",
                compute_type="float16",
                cpu_threads=4,
                num_workers=2,
                local_files_only=True,
            )
            mock_vad.assert_called_once()
            self.assertEqual(model.transcribe.call_count, 1)
            self.assertFalse(model.transcribe.call_args.kwargs["vad_filter"])
            self.assertEqual(transcribe(b"\x00\x80\x00\x40\x00\x00"), "첫 번째")
            args, kwargs = model.transcribe.call_args
            np.testing.assert_array_equal(args[0], [-1.0, 0.5, 0.0])
            self.assertEqual(args[0].dtype, np.float32)
            self.assertTrue(kwargs["vad_filter"])
            self.assertEqual(kwargs["language"], "ko")
            self.assertEqual(kwargs["task"], "transcribe")
            self.assertFalse(kwargs["condition_on_previous_text"])


if __name__ == "__main__":
    unittest.main()
