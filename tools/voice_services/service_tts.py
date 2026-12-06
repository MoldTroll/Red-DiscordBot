"""한국어 음성 합성 워커. 설정 절차는 README-tts.md를 참고한다."""

import argparse
import asyncio
import hmac
import importlib.util
import io
import json
import logging
import math
import os
import re
import stat
import struct
import threading
import time
import wave
from collections import deque
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from urllib.request import parse_http_list

from aiohttp import ClientSession, ClientTimeout, web


CLOVA_EMOTIONS = {"neutral": "0", "happy": "2", "sad": "1", "angry": "3"}
CLOVA_SPEAKERS = {"vara", "vmikyung", "vdain", "vyuna", "vgoeun", "vdaeseong"}
DEFAULT_QWEN_SPEAKER = "Sohee"
QWEN_SPEAKERS = (
    DEFAULT_QWEN_SPEAKER,
    "Vivian",
    "Serena",
    "Uncle_Fu",
    "Dylan",
    "Eric",
    "Ryan",
    "Aiden",
    "Ono_Anna",
)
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
PCM_MEDIA_TYPE = "application/vnd.redvoice.pcm-v1"
PCM_BLOCK_BYTES = 65536
PCM_RATE = 24000


def _sibling_module(name):
    # Python 격리 모드에서도 모델 폴더나 작업 폴더를 모듈 검색 경로에 추가하지 않는다.
    path = Path(__file__).resolve().with_name(name + ".py")
    if not path.is_file():
        raise ValueError(f"설치 폴더에 {path.name} 파일이 필요합니다.")
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@cache
def piper_module():
    return _sibling_module("piper_plus")


@cache
def character_module():
    return _sibling_module("voice_character")


def positive_int(name, default):
    try:
        value = int(os.environ.get(name, default))
        if value > 0:
            return value
    except ValueError:
        pass
    raise ValueError(f"{name} must be a positive integer")


def credential(name):
    path_setting = f"{name}_FILE"
    if name in os.environ:
        raise ValueError(f"원문 환경 변수 {name}을 해제하고 {path_setting}을 설정하세요")
    path = os.environ.get(path_setting)
    if not path:
        raise ValueError(f"{path_setting}에 자격 증명 파일 경로를 설정하세요")

    # FIFO 등 특수 파일에서 시작 절차가 멈추지 않도록 열린 파일의 종류를 확인한다.
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    try:
        with os.fdopen(os.open(path, flags), "rb") as secret:
            if not stat.S_ISREG(os.fstat(secret.fileno()).st_mode):
                raise ValueError
            data = secret.read(4099)
    except (OSError, ValueError):
        raise ValueError(f"{path_setting}에서 일반 파일을 읽을 수 없습니다") from None
    value = data[:-2] if data.endswith(b"\r\n") else data.removesuffix(b"\n")
    if not 1 <= len(value) <= 4096 or any(c < 33 or c > 126 for c in value):
        raise ValueError(f"{path_setting}에는 공백 없는 ASCII 값 한 줄이 필요합니다 (최대 4096바이트)")
    return value.decode("ascii")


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
        if backend not in {"clova", "qwen", "qwen-character", "piper"}:
            raise ValueError("TTS_BACKEND must be clova, qwen, qwen-character or piper")
        token = credential("VOICE_SERVICE_TOKEN")
        host = os.environ.get("VOICE_HOST", "127.0.0.1").strip()
        port = positive_int("VOICE_PORT", 8766)
        if not host or port > 65535:
            raise ValueError("Set a nonempty VOICE_HOST and a VOICE_PORT from 1 to 65535")
        client_id = client_secret = ""
        if backend == "clova":
            speaker = os.environ.get("CLOVA_SPEAKER", "vara")
            client_id = credential("CLOVA_CLIENT_ID")
            client_secret = credential("CLOVA_CLIENT_SECRET")
            if speaker not in CLOVA_SPEAKERS:
                raise ValueError("CLOVA_SPEAKER must support all four Korean emotions")
        elif backend == "qwen":
            speaker = os.environ.get("TTS_QWEN_SPEAKER", DEFAULT_QWEN_SPEAKER)
            if speaker not in QWEN_SPEAKERS:
                raise ValueError("TTS_QWEN_SPEAKER에 Qwen3-TTS 기본 화자 이름을 지정하세요.")
        elif backend == "qwen-character":
            speaker = os.environ.get("TTS_QWEN_CHARACTER", "")
            if not re.fullmatch("[0-9a-f]{32}", speaker):
                raise ValueError("TTS_QWEN_CHARACTER에 저장한 캐릭터 ID를 지정하세요.")
        else:
            speaker = os.environ.get("TTS_PIPER_SPEAKER", "nangdok")
            if speaker not in piper_module().PIPER_SPEAKERS:
                raise ValueError("TTS_PIPER_SPEAKER에 Piper Plus 한국어 화자 이름을 지정하세요.")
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
    """공급자 메타데이터를 제외하고 온전한 모노 PCM16 프레임을 반환한다."""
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


QWEN_REPOSITORY = "Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice"
QWEN_REVISION = "0c0e3051f131929182e2c023b9537f8b1c68adfe"
QWEN_BASE_REPOSITORY = "Qwen/Qwen3-TTS-12Hz-1.7B-Base"
QWEN_BASE_REVISION = "fd4b254389122332181a7c3db7f27e918eec64e3"
QWEN_FILES = (
    "config.json",
    "generation_config.json",
    "merges.txt",
    "model.safetensors",
    "preprocessor_config.json",
    "tokenizer_config.json",
    "vocab.json",
    "speech_tokenizer/config.json",
    "speech_tokenizer/configuration.json",
    "speech_tokenizer/model.safetensors",
    "speech_tokenizer/preprocessor_config.json",
)


class QwenCacheError(RuntimeError):
    pass


def load_qwen_model(repository, revision, *, fast=False):
    import torch
    from huggingface_hub import constants, snapshot_download
    from qwen_tts import Qwen3TTSModel

    # 프로세서와 음성 토크나이저도 같은 커밋의 로컬 디렉터리에서 읽도록 한다.
    snapshot = snapshot_download(
        repo_id=repository,
        revision=revision,
        allow_patterns=list(QWEN_FILES),
        local_files_only=constants.HF_HUB_OFFLINE,
    )
    if not all((Path(snapshot) / name).is_file() for name in QWEN_FILES):
        raise QwenCacheError("Qwen 캐시가 불완전합니다. 고정 리비전의 파일을 다시 준비하세요.")
    return Qwen3TTSModel.from_pretrained(
        snapshot,
        use_safetensors=True,
        local_files_only=True,
        trust_remote_code=False,
        device_map="cuda:0",
        dtype=torch.bfloat16,
        attn_implementation="sdpa" if fast else "eager",
    )


class QwenBackend:
    # 선택 설치한 워커에서만 CUDA 그래프를 사용한다. 일반 설치의 HTTP 응답은 WAV다.
    stream = None

    def __init__(self, speaker=DEFAULT_QWEN_SPEAKER):
        self.speaker = speaker

    def load(self, *, allow_fast=True):
        fast = allow_fast and Path(__file__).with_name("qwen-fast.enabled").is_file()
        self.model = load_qwen_model(QWEN_REPOSITORY, QWEN_REVISION, fast=fast)
        if fast:
            self._enable_fast()

    def _enable_fast(self):
        from importlib.metadata import version

        if version("faster-qwen3-tts") != "0.3.2":
            raise RuntimeError("가속 모드는 faster-qwen3-tts 0.3.2가 필요합니다.")
        from faster_qwen3_tts import FasterQwen3TTS
        from faster_qwen3_tts.predictor_graph import PredictorGraph
        from faster_qwen3_tts.talker_graph import TalkerGraph

        # 별도로 모델을 불러오지 않고 위에서 고정한 safetensors와 로컬 토크나이저를 사용한다.
        talker = self.model.model.talker
        predictor = talker.code_predictor
        config = self.model.model.config.talker_config
        self.model = FasterQwen3TTS(
            self.model,
            PredictorGraph(predictor, predictor.model.config, config.hidden_size, device="cuda:0"),
            TalkerGraph(talker.model, config, device="cuda:0", max_seq_len=2048),
            device="cuda:0",
        )
        self.model.warmup()
        # 첫 통화가 디코더 초기화를 기다리지 않도록 짧은 고정 입력으로 한 블록만 준비한다.
        probe = self._stream("안녕하세요.", "neutral")
        try:
            if not next(probe, None):
                raise RuntimeError("음성 디코더를 준비하지 못했습니다.")
        finally:
            probe.close()
        self.stream = self._stream

    def _prompt(self, text, tone):
        return dict(
            text=text,
            language="Korean",
            speaker=self.speaker,
            instruct=QWEN_INSTRUCTIONS[tone],
            max_new_tokens=1024,
        )

    @staticmethod
    def _pcm(waveform, rate):
        import numpy as np

        samples = np.asarray(waveform)
        if (
            samples.ndim != 1
            or not 0 < samples.size <= (MAX_AUDIO_BYTES - 44) // 2
            or not np.isfinite(samples).all()
            or not 8000 <= rate <= 48000
            or samples.size > rate * MAX_AUDIO_SECONDS
        ):
            raise ValueError("Invalid model audio")
        frames = np.clip(np.rint(np.clip(samples, -1, 1) * 32768), -32768, 32767).astype("<i2")
        return frames.tobytes()

    def synthesize(self, text, tone):
        waves, rate = self.model.generate_custom_voice(**self._prompt(text, tone))
        return pcm16_wav(self._pcm(waves[0], rate), rate)

    def _chunks(self, **kwargs):
        return self.model.generate_custom_voice_streaming(**kwargs)

    def _stream(self, text, tone):
        # 코덱 4프레임마다 약 320ms 분량을 생성한다. 요청 취소 시 생성기도 즉시 닫는다.
        chunks = self._chunks(**self._prompt(text, tone), chunk_size=4)
        try:
            for samples, rate, _ in chunks:
                if rate != PCM_RATE:
                    raise ValueError("Invalid stream sample rate")
                yield self._pcm(samples, rate)
        finally:
            chunks.close()


class QwenCharacterBackend(QwenBackend):
    def load(self, *, allow_fast=True):
        self.profile = character_module().load_profile(self.speaker)
        expected = os.environ.get("REDVOICE_CHARACTER_TUNING")
        if expected is not None and json.loads(expected) != [
            self.profile["pitch"],
            self.profile["speed"],
        ]:
            raise ValueError("시작 중에 캐릭터 설정이 바뀌었습니다. 다시 시작하세요.")
        self.adjusted = self.profile["pitch"] != 0 or self.profile["speed"] != 1
        self.fast = allow_fast and Path(__file__).with_name("qwen-fast.enabled").is_file()
        self.model = load_qwen_model(QWEN_BASE_REPOSITORY, QWEN_BASE_REVISION, fast=self.fast)
        # 검증한 원본의 샘플만 전달한다. 모델이 경로나 URL을 해석하거나 파일을 다시 열지 않는다.
        self.clone_prompt = self.model.create_voice_clone_prompt(
            ref_audio=self._reference_samples(self.profile["reference_bytes"]),
            ref_text=self.profile["text"],
            x_vector_only_mode=False,
        )
        if self.fast:
            self._enable_fast()
        # 음높이와 속도를 보정할 때는 블록 경계에서 소리가 끊기지 않도록 완성한 WAV를 보낸다.
        if self.adjusted:
            self.stream = None

    @staticmethod
    def _reference_samples(data):
        import numpy as np

        with wave.open(io.BytesIO(data), "rb") as wav:
            samples = np.frombuffer(wav.readframes(wav.getnframes()), dtype="<i2")
            return samples.astype(np.float32) / 32768, wav.getframerate()

    def _prompt(self, text, tone):
        prompt = dict(
            text=text, language="Korean", voice_clone_prompt=self.clone_prompt, max_new_tokens=1024
        )
        # Base의 표준 복제 API에는 감정 지시가 없다. 가속 확장이 있을 때만 추가한다.
        if self.fast and tone != "neutral":
            prompt["instruct"] = QWEN_INSTRUCTIONS[tone]
        return prompt

    def synthesize(self, text, tone):
        waves, rate = self.model.generate_voice_clone(**self._prompt(text, tone))
        if rate != PCM_RATE:
            raise ValueError("Invalid character sample rate")
        data = pcm16_wav(self._pcm(waves[0], rate), rate)
        return character_module().adjust_audio(data, self.profile) if self.adjusted else data

    def _chunks(self, **kwargs):
        return self.model.generate_voice_clone_streaming(**kwargs)


def error(status, message, headers=None):
    return web.json_response({"error": message}, status=status, headers=headers)


class _PCMStream:
    """GPU 스레드에서 생성한 24 kHz 모노 PCM16LE를 길이와 함께 보낸다."""

    def __init__(self):
        self.loop = asyncio.get_running_loop()
        self.stopped = threading.Event()
        # 오디오 두 블록 외에 생성 작업의 종료 통지를 위한 한 칸을 남긴다.
        self.slots = threading.Semaphore(2)
        self.blocks = asyncio.Queue(maxsize=3)
        self.response = web.StreamResponse(headers={"Content-Type": PCM_MEDIA_TYPE})

    def produce(self, stream, text, tone):
        if self.stopped.is_set():
            return
        chunks = iter(stream(text, tone))
        size = 0
        wire_size = 4
        try:
            while not self.stopped.is_set():
                try:
                    pcm = next(chunks)
                except StopIteration:
                    break
                if not isinstance(pcm, bytes) or not pcm or len(pcm) % 2:
                    raise ValueError("Invalid PCM block")
                size += len(pcm)
                count = (len(pcm) + PCM_BLOCK_BYTES - 1) // PCM_BLOCK_BYTES
                wire_size += len(pcm) + 4 * count
                if size > PCM_RATE * 2 * MAX_AUDIO_SECONDS or wire_size > MAX_AUDIO_BYTES:
                    raise ValueError("PCM stream too large")
                for offset in range(0, len(pcm), PCM_BLOCK_BYTES):
                    self.slots.acquire()
                    if self.stopped.is_set():
                        return
                    block = pcm[offset : offset + PCM_BLOCK_BYTES]
                    self.loop.call_soon_threadsafe(self.blocks.put_nowait, block)
            if not size:
                raise ValueError("Empty PCM stream")
        finally:
            # 모델과 생성기의 정리는 추론을 시작한 스레드에서 끝낸다.
            close = getattr(chunks, "close", None)
            if close is not None:
                close()

    async def send(self, request, work):
        work.add_done_callback(lambda _: self.blocks.put_nowait(None))
        try:
            while (block := await self.blocks.get()) is not None:
                self.slots.release()
                # 첫 블록 검증 전의 실패에는 일반 HTTP 오류를 반환할 수 있다.
                if not self.response.prepared:
                    await self.response.prepare(request)
                await self.response.write(struct.pack(">I", len(block)) + block)
            work.result()
            await self.response.write_eof(b"\0\0\0\0")
            return self.response
        finally:
            # 연결 종료나 시간 초과 때 대기 중인 생성 스레드도 깨운다.
            self.stopped.set()
            self.slots.release()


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
        handler_args={"auto_decompress": False, "handler_cancellation": True},
    )
    requests = deque()
    active = None

    async def resources(app):
        nonlocal backend
        async with ClientSession(
            timeout=ClientTimeout(total=config.timeout), auto_decompress=False
        ) as session:
            if backend is None:
                if config.backend == "clova":
                    backend = ClovaBackend(config, session)
                elif config.backend == "qwen":
                    backend = QwenBackend(config.speaker)
                elif config.backend == "qwen-character":
                    backend = QwenCharacterBackend(config.speaker)
                else:
                    backend = piper_module().PiperBackend(config.speaker)
            if config.backend != "clova":
                await asyncio.to_thread(backend.load)
            try:
                yield
            finally:
                if active is not None:
                    await asyncio.gather(active, return_exceptions=True)

    def release_slot(task):
        nonlocal active
        if not task.cancelled():
            task.exception()  # 요청 종료 후 발생한 예외도 공급자 정보를 기록하지 않고 회수한다.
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

        # 동시 요청이 같은 슬롯을 예약하지 않도록 검사와 예약 사이에 제어권을 넘기지 않는다.
        if active is not None:
            return error(429, "Synthesis is busy", {"Retry-After": "1"})
        now = time.monotonic()
        while requests and requests[0] <= now - 60:
            requests.popleft()
        if len(requests) >= config.rate_limit:
            retry = str(math.ceil(requests[0] + 60 - now))
            return error(429, "Rate limit reached", {"Retry-After": retry})
        requests.append(now)
        stream = None
        if (
            config.backend in {"qwen", "qwen-character"}
            and any(
                media.lower() == PCM_MEDIA_TYPE
                for line in request.headers.getall("Accept", ())
                for media in parse_http_list(line)
            )
            and callable(getattr(backend, "stream", None))
        ):
            stream = _PCMStream()
            work = asyncio.to_thread(stream.produce, backend.stream, text, tone)
        elif config.backend != "clova":
            work = asyncio.to_thread(backend.synthesize, text, tone)
        else:
            work = backend.synthesize(text, tone)
        active = asyncio.create_task(work)
        # HTTP 요청이 끝나도 진행 중인 합성 작업이 완료될 때까지 슬롯을 유지한다.
        active.add_done_callback(release_slot)
        try:
            async with asyncio.timeout(config.timeout):
                if stream is not None:
                    return await stream.send(request, active)
                result = await asyncio.shield(active)
            return web.Response(body=result, content_type="audio/wav")
        except TimeoutError:
            failure = error(504, "Synthesis timed out")
        except BackendUnavailable:
            failure = error(503, "Speech provider temporarily unavailable")
        except Exception as exc:
            if config.backend == "piper" and isinstance(exc, piper_module().UnpronounceableText):
                return error(400, "No pronounceable text")
            failure = error(502, "Synthesis failed")
        if stream is not None and stream.response.prepared:
            # 이미 보낸 오디오 뒤에 오류 내용이나 정상 종료 표식을 붙이지 않는다.
            transport = request.transport
            if failure.status == 504 and transport and transport.get_write_buffer_size():
                transport.abort()
            return stream.response
        return failure

    app.cleanup_ctx.append(resources)
    app.router.add_get("/health", health)
    app.router.add_post("/synthesize", synthesize)
    return app


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "--check-config",
        action="store_true",
        help="설정과 자격 증명 파일을 검증한 뒤 종료합니다",
    )
    args = parser.parse_args()
    try:
        config = Config.from_env()
        if args.check_config and config.backend == "piper":
            piper_module().check_assets()
        if args.check_config and config.backend == "qwen-character":
            character_module().load_profile(config.speaker)
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    if args.check_config:
        print("TTS 설정을 확인했습니다.")
        return
    # aiohttp 파서가 잘못된 요청 내용을 그대로 기록하는 것을 막는다.
    logging.getLogger("aiohttp.server").disabled = True
    web.run_app(create_app(config), host=config.host, port=config.port, access_log=None)


if __name__ == "__main__":
    main()
