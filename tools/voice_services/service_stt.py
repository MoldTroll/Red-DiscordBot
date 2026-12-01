"""Authenticated, local-model Korean speech transcription worker (Python 3.11+)."""

from __future__ import annotations

import asyncio
import hmac
import logging
import os
import struct
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from aiohttp import web


SAMPLE_RATE = 16_000
BYTES_PER_SECOND = SAMPLE_RATE * 2
PCM_SUBTYPE = bytes.fromhex("01000000 0000 1000 8000 00aa00389b71")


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

    @classmethod
    def from_env(cls) -> Config:
        def positive_int(name: str, default: int) -> int:
            value = os.environ.get(name, str(default))
            if not value.isascii() or not value.isdecimal() or int(value) < 1:
                raise ValueError(f"{name} must be a positive integer")
            return int(value)

        token = os.environ.get("VOICE_SERVICE_TOKEN", "")
        if not token or not token.isascii() or not token.isprintable() or " " in token:
            raise ValueError("Set VOICE_SERVICE_TOKEN to a nonempty printable ASCII token")
        host = os.environ.get("VOICE_HOST", "127.0.0.1")
        if not host.strip():
            raise ValueError("VOICE_HOST must contain a bind address")
        port = positive_int("VOICE_PORT", 8765)
        if port > 65535:
            raise ValueError("VOICE_PORT must be at most 65535")
        device = os.environ.get("STT_DEVICE", "cpu")
        if device not in ("cpu", "cuda"):
            raise ValueError("STT_DEVICE must be cpu or cuda")
        path = os.environ.get("STT_MODEL")
        if not path:
            raise ValueError("Set STT_MODEL to a local CTranslate2 model directory")
        model_path = Path(path).expanduser().resolve()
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
            cpu_threads=positive_int("STT_CPU_THREADS", 2),
            max_concurrency=positive_int("STT_MAX_CONCURRENCY", 1),
            max_seconds=positive_int("STT_MAX_SECONDS", 30),
        )


def load_transcriber(config: Config) -> Callable[[bytes], str]:
    # The worker only accepts a complete local model. Keep Hub clients offline too.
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

    # Exercise both native backends before advertising readiness. VAD would
    # discard the probe before the decoder ran if enabled for the second call.
    probe = np.zeros(SAMPLE_RATE, dtype=np.float32)
    get_speech_timestamps(probe)
    decode(probe, vad=False)

    def transcribe(pcm: bytes) -> str:
        audio = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
        return decode(audio, vad=True)

    return transcribe


def extract_pcm(wav: bytes, max_bytes: int) -> bytes:
    """Validate the RIFF boundaries and extract a single packed PCM16 data chunk."""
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
            if codec == 0xFFFE and size >= 40:  # WAVE_FORMAT_EXTENSIBLE with PCM subtype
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


def create_app(config: Config, transcribe: Callable[[bytes], str]) -> web.Application:
    max_bytes = config.max_seconds * BYTES_PER_SECOND
    body_limit = max_bytes + 65536  # Allow space for RIFF headers and metadata.
    slots = asyncio.BoundedSemaphore(config.max_concurrency)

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
        return web.json_response({"status": "ok"})

    def run_inference(pcm: bytes) -> str | None:
        try:
            return transcribe(pcm)
        except Exception:
            # Native and model errors may contain inputs. Emit a fixed message only.
            logging.getLogger(__name__).error("STT inference failed")
            return None

    async def transcribe_request(request):
        encoding = request.headers.get("Content-Encoding", "identity").lower()
        if request.content_type != "audio/wav" or encoding != "identity":
            raise web.HTTPUnsupportedMediaType(text="Expected uncompressed audio/wav")
        if request.content_length is not None and request.content_length > body_limit:
            raise web.HTTPRequestEntityTooLarge(max_size=body_limit)
        if slots.locked():
            raise web.HTTPServiceUnavailable(text="STT worker busy", headers={"Retry-After": "1"})

        await slots.acquire()
        future = None
        try:
            try:
                wav = await asyncio.wait_for(request.read(), timeout=30)
            except asyncio.TimeoutError:
                raise web.HTTPRequestTimeout(text="WAV upload timed out") from None
            pcm = extract_pcm(wav, max_bytes)
            if pcm.count(0) == len(pcm):
                return web.json_response({"text": ""})
            future = asyncio.get_running_loop().run_in_executor(None, run_inference, pcm)
            # Cancelling an HTTP handler cannot stop native inference. The slot
            # belongs to the running job until it finishes, even after disconnect.
            future.add_done_callback(lambda _: slots.release())
            result = await asyncio.shield(future)
            if result is None:
                raise web.HTTPInternalServerError(text="STT inference failed")
            return web.json_response({"text": result})
        finally:
            if future is None:
                slots.release()

    # Protocol parse errors may include raw request bytes. Suppress framework
    # access and protocol logging even when run by an external AppRunner.
    protocol_logger = logging.getLogger("voice_stt.protocol")
    protocol_logger.disabled = True
    app = web.Application(
        middlewares=[authenticate],
        client_max_size=body_limit,
        handler_args={"access_log": None, "logger": protocol_logger, "auto_decompress": False},
    )
    app.router.add_get("/health", health)
    app.router.add_post("/transcribe", transcribe_request)
    return app


def main() -> None:
    try:
        config = Config.from_env()
        transcribe = load_transcriber(config)
    except ValueError as exc:
        raise SystemExit(f"STT startup failed: {exc}") from None
    except (ImportError, OSError, RuntimeError) as exc:
        raise SystemExit(f"STT startup failed ({type(exc).__name__}): {exc}") from None
    web.run_app(create_app(config, transcribe), host=config.host, port=config.port)


if __name__ == "__main__":
    main()
