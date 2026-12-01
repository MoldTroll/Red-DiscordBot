"""Standalone Korean text-to-speech worker. See README-tts.md for configuration."""

import asyncio
import hmac
import io
import json
import logging
import math
import os
import struct
import time
import wave
from collections import deque
from dataclasses import dataclass, field

from aiohttp import ClientSession, ClientTimeout, web


CLOVA_EMOTIONS = {"neutral": "0", "happy": "2", "sad": "1", "angry": "3"}
CLOVA_SPEAKERS = {"vara", "vmikyung", "vdain", "vyuna", "vgoeun", "vdaeseong"}
QWEN_INSTRUCTIONS = {
    "neutral": "Speak calmly in a natural, neutral tone.",
    "happy": "Speak with a bright and joyful voice.",
    "sad": "Speak softly with sadness in your voice.",
    "angry": "Speak in a firm, angry tone.",
}
MAX_BODY_BYTES = 8192
MAX_AUDIO_BYTES = 8 * 1024 * 1024
MAX_AUDIO_SECONDS = 120
MAX_TEXT_LENGTH = 200


def positive_int(name, default):
    try:
        value = int(os.environ.get(name, default))
        if value > 0:
            return value
    except ValueError:
        pass
    raise ValueError(f"{name} must be a positive integer")


def credential(name):
    value = os.environ.get(name, "")
    if not value or not value.isascii() or any(not (33 <= ord(c) <= 126) for c in value):
        raise ValueError(f"{name} must contain visible ASCII characters without spaces")
    return value


@dataclass(frozen=True)
class Config:
    host: str
    port: int
    token: str = field(repr=False)
    backend: str
    rate_limit: int
    timeout: int
    speaker: str
    client_id: str = field(repr=False)
    client_secret: str = field(repr=False)

    @classmethod
    def from_env(cls):
        backend = os.environ.get("TTS_BACKEND", "clova").lower()
        if backend not in {"clova", "qwen"}:
            raise ValueError("TTS_BACKEND must be clova or qwen")
        token = credential("VOICE_SERVICE_TOKEN")
        host = os.environ.get("VOICE_HOST", "127.0.0.1").strip()
        port = positive_int("VOICE_PORT", 8766)
        if not host or port > 65535:
            raise ValueError("Set a nonempty VOICE_HOST and a VOICE_PORT from 1 to 65535")
        speaker = os.environ.get("CLOVA_SPEAKER", "vara")
        client_id = client_secret = ""
        if backend == "clova":
            client_id = credential("CLOVA_CLIENT_ID")
            client_secret = credential("CLOVA_CLIENT_SECRET")
            if speaker not in CLOVA_SPEAKERS:
                raise ValueError("CLOVA_SPEAKER must support all four Korean emotions")
        return cls(
            host,
            port,
            token,
            backend,
            positive_int("TTS_MAX_REQUESTS_PER_MINUTE", 30),
            positive_int("TTS_TIMEOUT_SECONDS", 60),
            speaker,
            client_id,
            client_secret,
        )


def pcm16_wav(frames, rate):
    output = io.BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        wav.writeframes(frames)
    return output.getvalue()


def clova_wav(data):
    """Extract complete mono PCM16 frames and discard any provider metadata."""
    if (
        data[:4] != b"RIFF"
        or data[8:12] != b"WAVE"
        or len(data) != 8 + int.from_bytes(data[4:8], "little")
    ):
        raise ValueError("Invalid RIFF/WAVE")
    offset = 12
    valid_format = False
    while offset + 8 <= len(data):
        kind, size = struct.unpack_from("<4sI", data, offset)
        start = offset + 8
        end = start + size
        if end > len(data):
            break
        if kind == b"fmt " and size >= 16:
            valid_format = struct.unpack_from("<HHIIHH", data, start) == (
                1,
                1,
                24000,
                48000,
                2,
                16,
            )
        if (
            kind == b"data"
            and valid_format
            and 0 < size <= 48000 * MAX_AUDIO_SECONDS
            and size % 2 == 0
        ):
            return pcm16_wav(memoryview(data)[start:end], 24000)
        offset = end + (size % 2)
    raise ValueError("Expected mono 24 kHz PCM16 WAV")


class BackendUnavailable(Exception):
    pass


class ClovaBackend:
    endpoint = "https://naveropenapi.apigw.ntruss.com/tts-premium/v1/tts"

    def __init__(self, config, session):
        self.config = config
        self.session = session

    async def synthesize(self, text, tone):
        headers = {
            "Accept-Encoding": "identity",
            "X-NCP-APIGW-API-KEY-ID": self.config.client_id,
            "X-NCP-APIGW-API-KEY": self.config.client_secret,
        }
        form = {
            "text": text,
            "speaker": self.config.speaker,
            "emotion": CLOVA_EMOTIONS[tone],
            "speed": "0",
            "volume": "0",
            "pitch": "0",
            "format": "wav",
            "sampling-rate": "24000",
        }
        async with self.session.post(
            self.endpoint, data=form, headers=headers, allow_redirects=False
        ) as response:
            if response.status in (429, 503):
                raise BackendUnavailable
            if response.status != 200:
                raise ValueError("CLOVA synthesis failed")
            if response.content_length is not None and response.content_length > MAX_AUDIO_BYTES:
                raise ValueError("CLOVA audio too large")
            data = bytearray()
            async for chunk in response.content.iter_chunked(65536):
                if len(data) + len(chunk) > MAX_AUDIO_BYTES:
                    raise ValueError("CLOVA audio too large")
                data.extend(chunk)
        return clova_wav(data)


class QwenBackend:
    def load(self):
        import torch
        from qwen_tts import Qwen3TTSModel

        self.model = Qwen3TTSModel.from_pretrained(
            "Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice",
            device_map="cuda:0",
            dtype=torch.bfloat16,
            attn_implementation="eager",
        )

    def synthesize(self, text, tone):
        import numpy as np

        waves, rate = self.model.generate_custom_voice(
            text=text,
            language="Korean",
            speaker="Sohee",
            instruct=QWEN_INSTRUCTIONS[tone],
            max_new_tokens=1024,
        )
        samples = np.asarray(waves[0])
        if (
            samples.ndim != 1
            or not 0 < samples.size <= (MAX_AUDIO_BYTES - 44) // 2
            or not np.isfinite(samples).all()
            or not 8000 <= rate <= 48000
            or samples.size > rate * MAX_AUDIO_SECONDS
        ):
            raise ValueError("Invalid model audio")
        frames = np.clip(np.rint(np.clip(samples, -1, 1) * 32768), -32768, 32767).astype("<i2")
        return pcm16_wav(frames.tobytes(), rate)


def error(status, message, headers=None):
    return web.json_response({"error": message}, status=status, headers=headers)


def create_app(config, backend=None):
    @web.middleware
    async def authenticate(request, handler):
        scheme, _, token = request.headers.get("Authorization", "").partition(" ")
        if (
            scheme.lower() != "bearer"
            or not token.isascii()
            or not hmac.compare_digest(token, config.token)
        ):
            return error(401, "Bearer token required", {"WWW-Authenticate": "Bearer"})
        return await handler(request)

    app = web.Application(
        middlewares=[authenticate],
        client_max_size=MAX_BODY_BYTES,
        handler_args={"auto_decompress": False},
    )
    requests = deque()
    active = None

    async def resources(app):
        nonlocal backend
        async with ClientSession(
            timeout=ClientTimeout(total=config.timeout), auto_decompress=False
        ) as session:
            if backend is None:
                backend = (
                    ClovaBackend(config, session) if config.backend == "clova" else QwenBackend()
                )
            if config.backend == "qwen":
                await asyncio.to_thread(backend.load)
            try:
                yield
            finally:
                if active is not None:
                    await asyncio.gather(active, return_exceptions=True)

    def release_slot(task):
        nonlocal active
        if not task.cancelled():
            task.exception()  # Observe late failures without logging private provider details.
        active = None

    async def health(request):
        return web.json_response({"status": "ok"})

    async def synthesize(request):
        nonlocal active
        if (
            request.content_type != "application/json"
            or request.headers.get("Content-Encoding", "identity").lower() != "identity"
        ):
            return error(415, "Send uncompressed application/json")
        try:
            async with asyncio.timeout(10):
                body = await request.read()
            payload = json.loads(body.decode("utf-8"))
        except web.HTTPRequestEntityTooLarge:
            return error(413, "JSON body too large")
        except TimeoutError:
            return error(408, "Request body timed out")
        except (ValueError, RecursionError):
            return error(400, "Invalid UTF-8 JSON")
        if not isinstance(payload, dict) or payload.keys() != {"text", "tone"}:
            return error(400, "Expected text and tone")
        text, tone = payload["text"], payload["tone"]
        if not isinstance(tone, str) or tone not in CLOVA_EMOTIONS:
            return error(400, "Unknown tone")
        if not isinstance(text, str) or not 0 < len(text := text.strip()) <= MAX_TEXT_LENGTH:
            return error(400, "Text must contain 1 to 200 characters")
        try:
            text.encode("utf-8")
        except UnicodeEncodeError:
            return error(400, "Invalid Unicode text")

        # All admission checks and the reservation run without yielding on the event loop.
        if active is not None:
            return error(429, "Synthesis is busy", {"Retry-After": "1"})
        now = time.monotonic()
        while requests and requests[0] <= now - 60:
            requests.popleft()
        if len(requests) >= config.rate_limit:
            retry = str(math.ceil(requests[0] + 60 - now))
            return error(429, "Rate limit reached", {"Retry-After": retry})
        requests.append(now)
        if config.backend == "qwen":
            work = asyncio.to_thread(backend.synthesize, text, tone)
        else:
            work = backend.synthesize(text, tone)
        active = asyncio.create_task(work)
        # Keep the slot while GPU work finishes after an HTTP timeout or disconnect.
        active.add_done_callback(release_slot)
        try:
            result = await asyncio.wait_for(asyncio.shield(active), timeout=config.timeout)
        except TimeoutError:
            return error(504, "Synthesis timed out")
        except BackendUnavailable:
            return error(503, "Speech provider temporarily unavailable")
        except Exception:
            return error(502, "Synthesis failed")
        return web.Response(body=result, content_type="audio/wav")

    app.cleanup_ctx.append(resources)
    app.router.add_get("/health", health)
    app.router.add_post("/synthesize", synthesize)
    return app


def main():
    try:
        config = Config.from_env()
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    # aiohttp's low-level HTTP parser can otherwise log the contents of malformed requests.
    logging.getLogger("aiohttp.server").disabled = True
    web.run_app(create_app(config), host=config.host, port=config.port, access_log=None)


if __name__ == "__main__":
    main()
