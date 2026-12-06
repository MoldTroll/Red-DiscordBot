"""한국어 STT 워커의 루프백 HTTP 계약과 실행 설정을 검증한다."""

import asyncio
import io
import logging
import os
import threading
import traceback
import unittest
import wave
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from aiohttp import ClientSession, web
from aiohttp.test_utils import TestClient, TestServer

from service_stt import MAX_TOKEN_BYTES, Config, create_app, extract_pcm, load_transcriber
from whisper_cpp_backend import DLL_SEARCH_FLAGS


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
    async def client(self, transcribe, *, recording=None, **settings):
        config = Config(token=TOKEN, **settings)
        client = TestClient(TestServer(create_app(config, transcribe, recording=recording)))
        self.addAsyncCleanup(client.close)
        await client.start_server()
        return client

    async def test_bearer_token_required_on_all_routes(self):
        transcribe = Mock(return_value="다음")
        client = await self.client(transcribe)
        for method, path in (
            ("GET", "/health"),
            ("POST", "/transcribe"),
            ("POST", "/v2/transcribe"),
        ):
            for credential in (None, "Basic abc", "Bearer wrong", "Bearer 잘못됨"):
                with self.subTest(path=path, credential=credential):
                    headers = {"Content-Type": "audio/wav"}
                    if credential:
                        headers["Authorization"] = credential
                    async with client.request(method, path, headers=headers) as response:
                        self.assertEqual(response.status, 401)
        async with client.get("/health", headers=AUTH) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(
                await response.json(), {"status": "ok", "transcription": "redvoice-v2"}
            )
        transcribe.assert_not_called()

    async def test_only_one_explicit_v2_opt_in_can_record(self):
        recording = Mock()
        client = await self.client(Mock(return_value="예시"), recording=recording)
        v2 = "application/vnd.redvoice.wav-v2"
        for path, media_type, flags, expected in (
            ("/transcribe", "audio/wav", [], 200),
            ("/transcribe", "audio/wav", ["1"], 200),
            ("/transcribe", v2, ["1"], 415),
            ("/v2/transcribe", "audio/wav", ["1"], 415),
            ("/v2/transcribe", v2, [], 200),
            ("/v2/transcribe", v2, ["0"], 200),
            ("/v2/transcribe", v2, ["yes"], 400),
            ("/v2/transcribe", v2, ["1,1"], 400),
            ("/v2/transcribe", v2, ["1", "1"], 400),
            ("/v2/transcribe", v2, ["0", "1"], 400),
        ):
            with self.subTest(path=path, media_type=media_type, flags=flags):
                headers = [*AUTH.items(), ("Content-Type", media_type)]
                headers.extend(("X-RedVoice-Record", flag) for flag in flags)
                async with client.post(path, headers=headers, data=wav()) as response:
                    self.assertEqual(response.status, expected)
        recording.record.assert_not_called()

        headers = {**AUTH, "Content-Type": v2, "X-RedVoice-Record": "1"}
        async with client.post("/v2/transcribe", headers=headers, data=wav()) as response:
            self.assertEqual(await response.json(), {"text": "예시"})
        recording.record.assert_called_once_with(recording.ticket.return_value, 200, "예시")

    async def test_invalid_header_octets_rejected_before_the_handler(self):
        # HTTP 파서는 UTF-8로 해석할 수 없는 헤더 바이트를 surrogateescape로 보존한다.
        app = create_app(Config(token=TOKEN), Mock())
        request = Mock()
        request.headers.getall.return_value = ["Bearer \udcff"]
        with self.assertRaises(web.HTTPUnauthorized):
            await app.middlewares[0](request, None)

    async def test_mono_pcm_and_korean_transcript(self):
        transcribe = Mock(return_value="안녕하세요")
        client = await self.client(transcribe, max_seconds=1)
        pcm = PCM * 5  # WAV 헤더를 제외한 PCM 길이는 정확히 1초다.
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


class TestSTTCredentials(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        model = directory / "model"
        model.mkdir()
        for name in ("model.bin", "config.json", "tokenizer.json"):
            (model / name).touch()
        self.token_file = directory / "private-token-location"
        self.enterContext(patch.dict(os.environ, {"STT_MODEL": str(model)}, clear=True))

    def assert_credentials_rejected(self):
        with self.assertRaises(ValueError) as raised:
            Config.from_env()
        error = "".join(traceback.format_exception(raised.exception))
        for private in (TOKEN, self.token_file.name, str(self.token_file)):
            self.assertNotIn(private, error)

    def test_token_file_with_optional_final_newline(self):
        os.environ["VOICE_SERVICE_TOKEN_FILE"] = str(self.token_file)
        for ending in (b"", b"\n", b"\r\n"):
            with self.subTest(ending=ending):
                content = TOKEN.encode("ascii") + ending
                self.token_file.write_bytes(content)
                config = Config.from_env()
                self.assertEqual(config.token, TOKEN)
                self.assertNotIn(TOKEN, repr(config))
                self.assertNotIn(self.token_file.name, repr(config))
                self.assertEqual(self.token_file.read_bytes(), content)

    def test_invalid_token_file_contents(self):
        os.environ["VOICE_SERVICE_TOKEN_FILE"] = str(self.token_file)
        token = TOKEN.encode("ascii")
        for content in (
            b"",
            b"\n",
            token + b"\nnext",
            token + b"\n\n",
            token + b"\r\n\r\n",
            token + b"\r",
            b"\xef\xbb\xbf" + token,
            token + "한".encode(),
            b" " + token,
            token + b" ",
            token + b"\t",
            token + b"\x00",
            b"x" * (MAX_TOKEN_BYTES + 1),
        ):
            with self.subTest(content_length=len(content)):
                self.token_file.write_bytes(content)
                self.assert_credentials_rejected()
                self.assertEqual(self.token_file.read_bytes(), content)

    def test_missing_credentials_or_unusable_file(self):
        self.assert_credentials_rejected()
        os.environ["VOICE_SERVICE_TOKEN_FILE"] = ""
        self.assert_credentials_rejected()
        os.environ["VOICE_SERVICE_TOKEN_FILE"] = str(self.token_file)
        self.assert_credentials_rejected()
        self.assertFalse(self.token_file.exists())

    def test_replaced_token_file_applies_only_to_the_next_start(self):
        os.environ["VOICE_SERVICE_TOKEN_FILE"] = str(self.token_file)
        self.token_file.write_bytes(TOKEN.encode("ascii"))
        running = Config.from_env()
        replacement = self.token_file.with_suffix(".new")
        content = b"x" * MAX_TOKEN_BYTES + b"\r\n"
        replacement.write_bytes(content)
        replacement.replace(self.token_file)
        self.assertEqual(running.token, TOKEN)
        self.assertEqual(Config.from_env().token, "x" * MAX_TOKEN_BYTES)
        self.assertEqual(self.token_file.read_bytes(), content)

    def test_direct_token_remains_compatible(self):
        os.environ["VOICE_SERVICE_TOKEN"] = TOKEN
        config = Config.from_env()
        self.assertEqual(config.token, TOKEN)
        self.assertNotIn(TOKEN, repr(config))
        for invalid in ("", " " + TOKEN, TOKEN + "\t", TOKEN + "\n", TOKEN + "한"):
            with self.subTest(invalid=invalid):
                os.environ["VOICE_SERVICE_TOKEN"] = invalid
                self.assert_credentials_rejected()

    def test_whisper_cpp_requires_file_even_with_valid_direct_token(self):
        os.environ.update(STT_BACKEND="whisper.cpp", VOICE_SERVICE_TOKEN=TOKEN)
        with self.assertRaisesRegex(ValueError, "VOICE_SERVICE_TOKEN_FILE"):
            Config.from_env()
        self.token_file.write_text(TOKEN, encoding="ascii")
        os.environ["VOICE_SERVICE_TOKEN_FILE"] = str(self.token_file)
        with self.assertRaisesRegex(ValueError, "only one"):
            Config.from_env()

    def test_conflicting_sources_are_rejected_even_if_one_is_empty(self):
        self.token_file.write_bytes(TOKEN.encode("ascii"))
        for direct, path in (
            (TOKEN, str(self.token_file)),
            ("", str(self.token_file)),
            (TOKEN, ""),
        ):
            with self.subTest(direct=direct, path_configured=bool(path)):
                os.environ.update(VOICE_SERVICE_TOKEN=direct, VOICE_SERVICE_TOKEN_FILE=path)
                self.assert_credentials_rejected()
        self.assertEqual(self.token_file.read_bytes(), TOKEN.encode("ascii"))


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


class TestWhisperCppBackend(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.model = directory / "다국어 모델.bin"
        self.model.touch()
        self.bridge = directory / "RedVoiceWhisper.dll"
        self.vad = directory / "ggml-silero-v6.2.0.bin"
        self.bridge.touch()
        self.runtime = directory / "official runtime"
        self.runtime.mkdir()
        (self.runtime / "whisper.dll").touch()
        token_file = directory / "token"
        token_file.write_text(TOKEN, encoding="ascii")
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "VOICE_SERVICE_TOKEN_FILE": str(token_file),
                    "STT_MODEL": str(self.model),
                    "STT_BACKEND": "whisper.cpp",
                    "STT_WHISPER_CPP_DIR": str(self.runtime),
                    "STT_WHISPER_CPP_BRIDGE": str(self.bridge),
                },
                clear=True,
            )
        )
        self.dll = Mock(spec_set=["stt_open_v2", "stt_transcribe", "stt_close"])
        self.dll.stt_open_v2.return_value = 123
        self.windows = SimpleNamespace(name="nt", environ=os.environ, add_dll_directory=Mock())
        self.enterContext(patch("whisper_cpp_backend.os", self.windows))
        self.load_dll = self.enterContext(patch("whisper_cpp_backend.ctypes.CDLL"))
        self.load_dll.side_effect = [Mock(), self.dll]

    def test_config_requires_pinned_runtime_model_bridge_and_positive_slot_count(self):
        for key, invalid in (
            ("STT_BACKEND", "typo"),
            ("STT_DEVICE", "auto"),
            ("STT_MODEL", str(self.runtime)),
            ("STT_WHISPER_CPP_DIR", str(self.model.parent)),
            ("STT_WHISPER_CPP_BRIDGE", self.bridge.name),
            ("STT_WHISPER_CPP_BRIDGE", str(self.model.parent / "missing.dll")),
            ("STT_MAX_CONCURRENCY", "0"),
            ("STT_CPU_THREADS", str(2**31)),
        ):
            with self.subTest(key=key, value=invalid), patch.dict(os.environ, {key: invalid}):
                with self.assertRaisesRegex(ValueError, key):
                    Config.from_env()
        self.load_dll.assert_not_called()

    def test_rejects_old_bridge_before_calling_its_incompatible_initializer(self):
        old_dll = Mock(spec_set=["stt_open", "stt_transcribe", "stt_close"])
        self.load_dll.side_effect = [Mock(), old_dll]
        with self.assertRaisesRegex(RuntimeError, "Cannot load the pinned whisper.cpp bridge"):
            load_transcriber(Config.from_env())
        self.assertEqual(old_dll.mock_calls, [])
        self.windows.add_dll_directory.return_value.close.assert_called_once_with()

    async def test_two_slots_release_disconnected_waiters_and_drain_active_inference(self):
        os.environ["STT_MAX_CONCURRENCY"] = "2"
        config = Config.from_env()
        transcribe = load_transcriber(config)
        self.addCleanup(transcribe.close)
        loop = asyncio.get_running_loop()
        first_started = asyncio.Event()
        waiting = asyncio.Event()
        disconnected = asyncio.Event()
        cleanup_started = asyncio.Event()
        release = threading.Event()
        second_pcm = b"\x00\x10\x00\xf0" * 1600
        abandoned_pcm = b"\x00\x30\x00\xd0" * 1600

        def observe_upload(wave_bytes, limit):
            pcm = extract_pcm(wave_bytes, limit)
            if pcm != PCM:
                waiting.set()
            return pcm

        def decode(handle, samples, count):
            self.assertEqual(handle, 123)
            if samples[0] == 8192:
                loop.call_soon_threadsafe(first_started.set)
                self.assertTrue(release.wait(10))
                return "첫 번째".encode()
            self.assertEqual(samples[0], 4096)
            return "두 번째".encode()

        @web.middleware
        async def observe_disconnect(request, handler):
            try:
                return await handler(request)
            except asyncio.CancelledError:
                disconnected.set()
                raise

        async def observe_cleanup(app):
            cleanup_started.set()

        self.enterContext(patch("service_stt.extract_pcm", observe_upload))
        self.dll.stt_transcribe.side_effect = decode
        app = create_app(config, transcribe)
        app.middlewares.insert(0, observe_disconnect)
        app.on_cleanup.insert(0, observe_cleanup)
        # run_app과 같은 기본 설정으로 실제 TCP 연결에서 서버 측 핸들러 취소를 검사한다.
        runner = web.AppRunner(app, handler_cancellation=False)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        url = f"http://127.0.0.1:{runner.addresses[0][1]}/transcribe"
        client = await self.enterAsyncContext(ClientSession())

        async def post(pcm):
            async with client.post(url, headers=WAV_HEADERS, data=wav(pcm)) as r:
                if r.status == 200:
                    return r.status, await r.json()
                return r.status, r.headers.get("Retry-After")

        async def queued(pcm):
            waiting.clear()
            task = asyncio.create_task(post(pcm))
            await asyncio.wait_for(waiting.wait(), 3)
            return task

        async def disconnect(task):
            disconnected.clear()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            await asyncio.wait_for(disconnected.wait(), 3)

        try:
            first = asyncio.create_task(post(PCM))
            await asyncio.wait_for(first_started.wait(), 3)
            abandoned = await queued(abandoned_pcm)
            self.assertEqual(await post(PCM), (503, "1"))
            await disconnect(abandoned)
            second = await queued(second_pcm)
            self.assertEqual(self.dll.stt_transcribe.call_count, 1)
            self.assertEqual(await post(PCM), (503, "1"))
            release.set()
            self.assertEqual(await first, (200, {"text": "첫 번째"}))
            self.assertEqual(await second, (200, {"text": "두 번째"}))
            self.assertEqual(self.dll.stt_transcribe.call_count, 2)

            release.clear()
            first_started.clear()
            active = asyncio.create_task(post(PCM))
            await asyncio.wait_for(first_started.wait(), 3)
            await disconnect(active)
            abandoned = await queued(abandoned_pcm)
            self.assertEqual(await post(PCM), (503, "1"))
            await disconnect(abandoned)
            closing = asyncio.create_task(runner.cleanup())
            await asyncio.wait_for(cleanup_started.wait(), 3)
            self.assertFalse(closing.done())
        finally:
            release.set()
        await asyncio.wait_for(closing, 5)
        self.assertEqual(self.dll.stt_transcribe.call_count, 3)
        transcribe.close()
        self.dll.stt_open_v2.assert_called_once_with(str(self.model), str(self.vad), 0, 2)
        self.dll.stt_close.assert_called_once_with(123)

    def test_reuses_probed_model_and_copies_pcm_and_utf8_in_memory(self):
        transcribe = load_transcriber(Config.from_env())
        self.addCleanup(transcribe.close)
        self.windows.add_dll_directory.assert_called_once_with(self.runtime)
        self.assertEqual(
            [(call.args[0], call.kwargs["winmode"]) for call in self.load_dll.call_args_list],
            [
                (str(self.runtime / "whisper.dll"), DLL_SEARCH_FLAGS),
                (str(self.bridge), DLL_SEARCH_FLAGS),
            ],
        )
        self.dll.stt_open_v2.assert_called_once_with(str(self.model), str(self.vad), 0, 2)
        self.dll.stt_transcribe.side_effect = [" 안녕하세요 ".encode(), b"", None]
        pcm = b"\x00\x80\xff\x7f"
        self.assertEqual(transcribe(pcm), "안녕하세요")
        self.assertEqual(transcribe(pcm), "")
        handle, samples, count = self.dll.stt_transcribe.call_args.args
        self.assertEqual((handle, list(samples), count), (123, [-32768, 32767], 2))
        with self.assertRaisesRegex(RuntimeError, "inference failed"):
            transcribe(pcm)
        transcribe.close()
        transcribe.close()
        self.dll.stt_close.assert_called_once_with(123)
        self.windows.add_dll_directory.return_value.close.assert_called_once_with()
        with self.assertRaisesRegex(RuntimeError, "closed"):
            transcribe(pcm)

    def test_cuda_probe_failure_aborts_without_retrying_on_cpu(self):
        os.environ.update(STT_DEVICE="cuda", CUBLASLT_LOG_FILE="unused", GGML_SCHED_DEBUG="1")
        self.dll.stt_open_v2.return_value = None
        with self.assertRaisesRegex(RuntimeError, "cuda warm-up failed"):
            load_transcriber(Config.from_env())
        self.dll.stt_open_v2.assert_called_once_with(str(self.model), str(self.vad), 1, 2)
        self.assertEqual(os.environ["CUDA_CACHE_DISABLE"], "1")
        self.assertNotIn("CUBLASLT_LOG_FILE", os.environ)
        self.assertNotIn("GGML_SCHED_DEBUG", os.environ)
        self.dll.stt_transcribe.assert_not_called()
        self.windows.add_dll_directory.return_value.close.assert_called_once_with()

    def enable_vulkan(self):
        os.environ["STT_DEVICE"] = "vulkan"
        self.enterContext(patch("service_stt.sysconfig.get_platform", return_value="win-amd64"))
        for name in ("ggml.dll", "ggml-base.dll", "ggml-vulkan.dll", "ggml-cpu.dll"):
            (self.runtime / name).touch()
        self.vad.touch()

    def test_vulkan_requires_whisper_cpp_on_windows_x64_and_a_vulkan_runtime(self):
        self.enable_vulkan()
        with patch.dict(os.environ, STT_BACKEND="faster-whisper"):
            with self.assertRaisesRegex(ValueError, "STT_DEVICE"):
                Config.from_env()
        for platform in ("win-arm64", "win32", "linux-x86_64"):
            with patch("service_stt.sysconfig.get_platform", return_value=platform):
                with self.assertRaisesRegex(ValueError, "Windows x64"):
                    Config.from_env()
        self.vad.unlink()
        with self.assertRaisesRegex(ValueError, "ggml-silero"):
            Config.from_env()
        self.vad.touch()
        for name in ("whisper.dll", "ggml.dll", "ggml-base.dll", "ggml-vulkan.dll"):
            with self.subTest(missing=name):
                (self.runtime / name).unlink()
                with self.assertRaisesRegex(ValueError, name):
                    Config.from_env()
                (self.runtime / name).touch()
        self.load_dll.assert_not_called()

    def test_vulkan_accepts_generic_or_instruction_set_specific_cpu_dll_for_vad(self):
        self.enable_vulkan()
        self.assertEqual(Config.from_env().device, "vulkan")
        (self.runtime / "ggml-cpu.dll").unlink()
        (self.runtime / "ggml-cpu-empty.dll").mkdir()
        with self.assertRaisesRegex(ValueError, "ggml-cpu"):
            Config.from_env()
        (self.runtime / "ggml-cpu-haswell.dll").touch()
        self.assertEqual(Config.from_env().device, "vulkan")
        self.load_dll.assert_not_called()

    def test_vulkan_probes_the_requested_device_and_reuses_the_model(self):
        self.enable_vulkan()
        os.environ.update(GGML_VK_PERF_LOGGER="1", STT_CPU_THREADS="8")
        transcribe = load_transcriber(Config.from_env())
        self.addCleanup(transcribe.close)
        self.assertNotIn("GGML_VK_PERF_LOGGER", os.environ)
        self.dll.stt_transcribe.side_effect = ["안녕하세요".encode(), b""]
        self.assertEqual(transcribe(PCM), "안녕하세요")
        self.assertEqual(transcribe(PCM), "")
        self.dll.stt_open_v2.assert_called_once_with(str(self.model), str(self.vad), 2, 8)

    def test_vulkan_probe_failure_aborts_without_retrying_on_cpu(self):
        self.enable_vulkan()
        self.dll.stt_open_v2.return_value = None
        with self.assertRaisesRegex(RuntimeError, "vulkan warm-up failed"):
            load_transcriber(Config.from_env())
        self.dll.stt_open_v2.assert_called_once_with(str(self.model), str(self.vad), 2, 2)
        self.dll.stt_transcribe.assert_not_called()
        self.windows.add_dll_directory.return_value.close.assert_called_once_with()

    def test_close_waits_for_inference_even_if_the_http_client_has_gone_away(self):
        transcribe = load_transcriber(Config.from_env())
        self.addCleanup(transcribe.close)
        started = threading.Event()
        release = threading.Event()
        closing = threading.Event()

        def decode(*args):
            started.set()
            self.assertTrue(release.wait(5))
            return b""

        def close():
            closing.set()
            transcribe.close()

        self.dll.stt_transcribe.side_effect = decode
        with ThreadPoolExecutor(max_workers=2) as executor:
            inference = executor.submit(transcribe, PCM)
            try:
                self.assertTrue(started.wait(5))
                cleanup = executor.submit(close)
                self.assertTrue(closing.wait(5))
                self.dll.stt_close.assert_not_called()
            finally:
                release.set()
            inference.result(timeout=5)
            cleanup.result(timeout=5)
        self.dll.stt_close.assert_called_once_with(123)


if __name__ == "__main__":
    unittest.main()
