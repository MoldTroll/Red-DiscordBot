"""로컬 모델로 한국어 발화를 전사하는 인증 HTTP 워커 (Python 3.11 이상)."""

from __future__ import annotations

import asyncio
import hmac
import logging
import os
import struct
import sys
import sysconfig
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from aiohttp import web


SAMPLE_RATE = 16_000
BYTES_PER_SECOND = SAMPLE_RATE * 2
PCM_SUBTYPE = bytes.fromhex("01000000 0000 1000 8000 00aa00389b71")
MAX_TOKEN_BYTES = 8190 - len("Bearer ")  # aiohttp 기본 헤더 값 길이에서 인증 접두사를 뺀다.


def read_service_token(*, require_file: bool = False) -> str:
    """시작 시 파일 참조 또는 기존 환경 설정에서 인증 토큰 하나를 읽는다."""
    path_value = os.environ.get("VOICE_SERVICE_TOKEN_FILE")
    token = os.environ.get("VOICE_SERVICE_TOKEN")
    if require_file and path_value is None:
        raise ValueError("Set VOICE_SERVICE_TOKEN_FILE for the whisper.cpp backend")
    if path_value is not None:
        if token is not None:
            raise ValueError(
                "Configure only one of VOICE_SERVICE_TOKEN_FILE and VOICE_SERVICE_TOKEN"
            )
        try:
            path = Path(path_value)
            if not path.is_file():
                raise OSError
            with path.open("rb") as stream:
                raw = stream.read(MAX_TOKEN_BYTES + 3)
            token = raw.removesuffix(b"\r\n" if raw.endswith(b"\r\n") else b"\n").decode("ascii")
        except (OSError, ValueError):
            raise ValueError(
                "VOICE_SERVICE_TOKEN_FILE must be a readable ASCII token file"
            ) from None
    if (
        not token
        or len(token) > MAX_TOKEN_BYTES
        or not token.isascii()
        or not token.isprintable()
        or " " in token
    ):
        raise ValueError("Configure a single printable ASCII token using VOICE_SERVICE_TOKEN_FILE")
    return token


@dataclass(frozen=True)
class Config:
    token: str = field(repr=False)
    host: str = "127.0.0.1"
    port: int = 8765
    model_path: Path | None = None
    device: str = "cpu"
    compute_type: str = "int8"
    cpu_threads: int = 2
    max_concurrency: int = 1
    max_seconds: int = 30
    backend: str = "faster-whisper"
    whisper_cpp_dir: Path | None = None
    whisper_cpp_bridge: Path | None = None

    @classmethod
    def from_env(cls) -> Config:
        def positive_int(name: str, default: int) -> int:
            value = os.environ.get(name, str(default))
            if not value.isascii() or not value.isdecimal() or int(value) < 1:
                raise ValueError(f"{name} must be a positive integer")
            return int(value)

        backend = os.environ.get("STT_BACKEND", "faster-whisper")
        if backend not in ("faster-whisper", "whisper.cpp"):
            raise ValueError("STT_BACKEND must be faster-whisper or whisper.cpp")
        token = read_service_token(require_file=backend == "whisper.cpp")
        host = os.environ.get("VOICE_HOST", "127.0.0.1")
        if not host.strip():
            raise ValueError("VOICE_HOST must contain a bind address")
        port = positive_int("VOICE_PORT", 8765)
        if port > 65535:
            raise ValueError("VOICE_PORT must be at most 65535")
        device = os.environ.get("STT_DEVICE", "cpu")
        if device not in ("cpu", "cuda", "vulkan"):
            raise ValueError("STT_DEVICE must be cpu, cuda or vulkan")
        if device == "vulkan" and (
            backend != "whisper.cpp" or sysconfig.get_platform() != "win-amd64"
        ):
            raise ValueError("STT_DEVICE=vulkan requires whisper.cpp on Windows x64")
        path = os.environ.get("STT_MODEL")
        if not path:
            raise ValueError("Set STT_MODEL to a local model")
        model_path = Path(path).expanduser().resolve()
        max_concurrency = positive_int("STT_MAX_CONCURRENCY", 1)
        cpu_threads = positive_int("STT_CPU_THREADS", 2)
        runtime = bridge = None
        if backend == "whisper.cpp":
            if not model_path.is_file():
                raise ValueError("STT_MODEL must be a local multilingual GGML file")
            runtime_value = os.environ.get("STT_WHISPER_CPP_DIR", "")
            runtime = Path(runtime_value).expanduser().resolve()
            if not runtime_value or not (runtime / "whisper.dll").is_file():
                raise ValueError("STT_WHISPER_CPP_DIR must contain the pinned whisper.dll")
            if device == "vulkan":
                for name in ("ggml.dll", "ggml-base.dll", "ggml-vulkan.dll"):
                    if not (runtime / name).is_file():
                        raise ValueError(f"STT_WHISPER_CPP_DIR must contain {name}")
                if not (runtime / "ggml-cpu.dll").is_file() and not any(
                    dll.is_file() for dll in runtime.glob("ggml-cpu-*.dll")
                ):
                    raise ValueError("STT_WHISPER_CPP_DIR requires a ggml-cpu DLL for VAD")
            bridge = Path(os.environ.get("STT_WHISPER_CPP_BRIDGE", "")).expanduser()
            if not bridge.is_absolute() or not bridge.is_file():
                raise ValueError(
                    "STT_WHISPER_CPP_BRIDGE must be an absolute path to the bridge DLL"
                )
            if device == "vulkan" and not bridge.with_name("ggml-silero-v6.2.0.bin").is_file():
                raise ValueError("STT_WHISPER_CPP_BRIDGE requires ggml-silero-v6.2.0.bin")
            if cpu_threads > 2**31 - 1:
                raise ValueError("STT_CPU_THREADS exceeds the whisper.cpp integer range")
        else:
            for name in ("model.bin", "config.json", "tokenizer.json"):
                if not (model_path / name).is_file():
                    raise ValueError(f"STT_MODEL must be a local directory containing {name}")
        return cls(
            token=token,
            host=host,
            port=port,
            model_path=model_path,
            device=device,
            compute_type=os.environ.get(
                "STT_COMPUTE_TYPE", "int8" if device == "cpu" else "float16"
            ),
            cpu_threads=cpu_threads,
            max_concurrency=max_concurrency,
            max_seconds=positive_int("STT_MAX_SECONDS", 30),
            backend=backend,
            whisper_cpp_dir=runtime,
            whisper_cpp_bridge=bridge,
        )


def load_transcriber(config: Config) -> Callable[[bytes], str]:
    if config.backend == "whisper.cpp":
        if __package__:
            from .whisper_cpp_backend import WhisperCppTranscriber
        else:
            from whisper_cpp_backend import WhisperCppTranscriber

        return WhisperCppTranscriber(
            config.whisper_cpp_bridge,
            config.whisper_cpp_dir,
            config.model_path,
            config.device,
            config.cpu_threads,
        )

    # 모델 파일은 모두 로컬에 있어야 한다. Hub 클라이언트의 네트워크 접근도 끈다.
    os.environ["HF_HUB_OFFLINE"] = "1"
    logging.getLogger("faster_whisper").disabled = True
    import numpy as np
    from faster_whisper import WhisperModel
    from faster_whisper.vad import get_speech_timestamps

    model = WhisperModel(
        str(config.model_path),
        device=config.device,
        compute_type=config.compute_type,
        cpu_threads=config.cpu_threads,
        num_workers=config.max_concurrency,
        local_files_only=True,
    )
    if "ko" not in model.supported_languages:
        raise ValueError("STT_MODEL must support Korean")

    def decode(audio: np.ndarray, vad: bool) -> str:
        segments, _ = model.transcribe(
            audio,
            language="ko",
            task="transcribe",
            vad_filter=vad,
            condition_on_previous_text=False,
            beam_size=1,
            temperature=0.0,
        )
        return " ".join(s.text.strip() for s in segments if s.text.strip())

    # 무음 샘플을 VAD가 먼저 걸러 내므로 디코더는 VAD를 끄고 따로 점검한다.
    probe = np.zeros(SAMPLE_RATE, dtype=np.float32)
    get_speech_timestamps(probe)
    decode(probe, vad=False)

    def transcribe(pcm: bytes) -> str:
        audio = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
        return decode(audio, vad=True)

    return transcribe


def extract_pcm(wav: bytes, max_bytes: int) -> bytes:
    """RIFF 청크 경계를 검증하고 PCM16 데이터 청크 하나를 반환한다."""
    if (
        len(wav) < 12
        or wav[:4] != b"RIFF"
        or wav[8:12] != b"WAVE"
        or struct.unpack_from("<I", wav, 4)[0] != len(wav) - 8
    ):
        raise web.HTTPBadRequest(text="Invalid RIFF/WAVE file")

    offset = 12
    have_format = False
    pcm = None
    while offset < len(wav):
        if len(wav) - offset < 8:
            raise web.HTTPBadRequest(text="Truncated WAV chunk")
        tag, size = struct.unpack_from("<4sI", wav, offset)
        start = offset + 8
        end = start + size
        offset = end + (size % 2)
        if offset > len(wav):
            raise web.HTTPBadRequest(text="Truncated WAV chunk")
        if tag == b"fmt ":
            if have_format or size < 16:
                raise web.HTTPBadRequest(text="Invalid WAV format chunk")
            codec, *audio_format = struct.unpack_from("<HHIIHH", wav, start)
            if codec == 0xFFFE and size >= 40:  # WAVE_FORMAT_EXTENSIBLE의 PCM 하위 형식
                extra, valid_bits = struct.unpack_from("<HH", wav, start + 16)
                subtype = wav[start + 24 : start + 40]
                if 22 <= extra <= size - 18 and valid_bits == 16 and subtype == PCM_SUBTYPE:
                    codec = 1
            if codec != 1 or audio_format != [1, SAMPLE_RATE, BYTES_PER_SECOND, 2, 16]:
                raise web.HTTPBadRequest(text="Expected mono 16 kHz signed PCM16")
            have_format = True
        elif tag == b"data":
            if not have_format or pcm is not None or size % 2:
                raise web.HTTPBadRequest(text="Invalid PCM data chunk")
            if size > max_bytes:
                raise web.HTTPRequestEntityTooLarge(max_size=max_bytes, actual_size=size)
            pcm = wav[start:end]
    if pcm is None:
        raise web.HTTPBadRequest(text="Missing PCM data")
    return pcm


def create_app(
    config: Config, transcribe: Callable[[bytes], str], *, recording=None
) -> web.Application:
    max_bytes = config.max_seconds * BYTES_PER_SECOND
    body_limit = max_bytes + 65536  # RIFF 헤더와 메타데이터 공간을 포함한다.
    slots = asyncio.BoundedSemaphore(config.max_concurrency)
    # HTTP 슬롯 수만큼 업로드와 대기를 허용하고 whisper.cpp 컨텍스트는 한 번에 하나만 실행한다.
    executor = ThreadPoolExecutor(max_workers=1) if config.backend == "whisper.cpp" else None
    model_turn = asyncio.Lock() if executor is not None else None

    @web.middleware
    async def authenticate(request, handler):
        values = request.headers.getall("Authorization", [])
        if len(values) == 1:
            scheme, _, credential = values[0].partition(" ")
            credential = credential.lstrip(" ")
            if (
                scheme.lower() == "bearer"
                and credential.isascii()
                and hmac.compare_digest(credential, config.token)
            ):
                return await handler(request)
        raise web.HTTPUnauthorized(headers={"WWW-Authenticate": "Bearer"})

    async def health(request):
        return web.json_response(
            {"status": "ok", "transcription": "redvoice-v2"}, headers={"Cache-Control": "no-store"}
        )

    def run_inference(pcm: bytes) -> str | None:
        try:
            return transcribe(pcm)
        except Exception:
            # 추론 오류에 입력이 포함될 수 있으므로 고정된 메시지만 기록한다.
            logging.getLogger(__name__).error("STT inference failed")
            return None

    async def transcribe_request(request):
        # 기존 경로는 기록을 허용하지 않는다. 새 경로에서도 명시적인 단일 동의만 인정한다.
        consent_route = request.match_info.route.name == "stt-v2"
        flags = request.headers.getall("X-RedVoice-Record", [])
        if consent_route and flags not in ([], ["0"], ["1"]):
            raise web.HTTPBadRequest(text="Invalid recording consent")
        opted_in = consent_route and flags == ["1"]
        ticket = recording.ticket() if opted_in and recording else None

        def respond(text, length):
            response = web.json_response({"text": text})
            if ticket is not None:
                recording.record(ticket, length * 1000 / BYTES_PER_SECOND, text)
            return response

        encoding = request.headers.get("Content-Encoding", "identity").lower()
        expected_type = "application/vnd.redvoice.wav-v2" if consent_route else "audio/wav"
        if request.content_type != expected_type or encoding != "identity":
            raise web.HTTPUnsupportedMediaType(text="Unsupported audio media type")
        if request.content_length is not None and request.content_length > body_limit:
            raise web.HTTPRequestEntityTooLarge(max_size=body_limit)
        if slots.locked():
            raise web.HTTPServiceUnavailable(text="STT worker busy", headers={"Retry-After": "1"})

        await slots.acquire()
        future = None
        owns_model_turn = False

        def release_resources(_=None):
            if owns_model_turn:
                model_turn.release()
            slots.release()

        try:
            try:
                wav = await asyncio.wait_for(request.read(), timeout=30)
            except asyncio.TimeoutError:
                raise web.HTTPRequestTimeout(text="WAV upload timed out") from None
            pcm = extract_pcm(wav, max_bytes)
            if pcm.count(0) == len(pcm):
                return respond("", len(pcm))
            if model_turn is not None:
                # 연결이 끊기면 이 대기는 취소된다. 실행 중인 작업만 끝까지 보호한다.
                await model_turn.acquire()
                owns_model_turn = True
            future = asyncio.get_running_loop().run_in_executor(executor, run_inference, pcm)
            future.add_done_callback(release_resources)
            result = await asyncio.shield(future)
            if result is None:
                raise web.HTTPInternalServerError(text="STT inference failed")
            return respond(result, len(pcm))
        finally:
            if future is None:
                release_resources()

    # HTTP 파싱 오류에 원문이 포함될 수 있다. 외부 AppRunner에서도 접근·프로토콜 로그를 끈다.
    protocol_logger = logging.getLogger("voice_stt.protocol")
    protocol_logger.disabled = True
    handler_args = {"access_log": None, "logger": protocol_logger, "auto_decompress": False}
    if model_turn is not None:
        # run_app과 외부 AppRunner가 모두 연결 종료를 대기 중인 핸들러에 전달한다.
        handler_args["handler_cancellation"] = True
    app = web.Application(
        middlewares=[authenticate],
        client_max_size=body_limit,
        handler_args=handler_args,
    )
    app.router.add_get("/health", health)
    app.router.add_post("/transcribe", transcribe_request)
    app.router.add_post("/v2/transcribe", transcribe_request, name="stt-v2")
    if executor is not None:

        async def drain_inferences(app):
            # 클라이언트가 먼저 떠났어도 이미 실행 중인 추론은 모델을 닫기 전에 마친다.
            await asyncio.to_thread(executor.shutdown)

        app.on_cleanup.append(drain_inferences)
    return app


def main() -> None:
    try:
        config = Config.from_env()
        if config.backend == "whisper.cpp":
            # 읽기 전용 설치 디렉터리에서도 시작 시 어댑터 바이트코드를 쓰지 않는다.
            sys.dont_write_bytecode = True
        transcribe = load_transcriber(config)
    except ValueError as exc:
        raise SystemExit(f"STT startup failed: {exc}") from None
    except (ImportError, OSError, RuntimeError) as exc:
        raise SystemExit(f"STT startup failed ({type(exc).__name__}): {exc}") from None
    try:
        recording = None
        if os.name == "nt" and os.environ.get("REDVOICE_STT_TRACE_PIPE"):
            try:
                if __package__:
                    from .stt_diagnostics import attach
                else:
                    from stt_diagnostics import attach
                recording = attach()
            except Exception:
                # 진단 채널을 열 수 없어도 전사는 계속 제공한다. 제어기는 시작 실패를 표시한다.
                pass
        web.run_app(
            create_app(config, transcribe, recording=recording), host=config.host, port=config.port
        )
    finally:
        close = getattr(transcribe, "close", None)
        if close is not None:
            close()


if __name__ == "__main__":
    main()
