"""실행 중인 STT 워커에 합성 비발화와 낮은 음량의 한국어 WAV를 보내 VAD를 점검한다."""

import argparse
from array import array
import http.client
import io
import json
import math
import os
from pathlib import Path
import random
import sys
from urllib.parse import urlsplit
import wave


RATE = 16_000
COUNT = RATE * 4


def make_wav(samples):
    pcm = array("h", samples)
    if sys.byteorder != "little":
        pcm.byteswap()
    stream = io.BytesIO()
    with wave.open(stream, "wb") as writer:
        writer.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
        writer.writeframes(pcm.tobytes())
    return stream.getvalue()


def noise_cases():
    yield "DC", make_wav(4000 for _ in range(COUNT))
    for label, hz in (("저주파", 60), ("중간 주파수", 440)):
        yield label, make_wav(
            round(4000 * math.sin(i * math.tau * hz / RATE)) for i in range(COUNT)
        )
    rng = random.Random(2026)
    yield "백색 잡음", make_wav(rng.randint(-4500, 4500) for _ in range(COUNT))

    def fan():
        # 저역 통과 잡음에 날개 회전음을 섞어 약하게 변조한다.
        filtered = 0
        for i in range(COUNT):
            filtered = 0.94 * filtered + 0.06 * rng.randint(-10000, 10000)
            phase = math.tau * i / RATE
            yield round(filtered + 2400 * math.sin(120 * phase) * (1 + 0.15 * math.sin(phase)))

    yield "팬 소음", make_wav(fan())


def quiet_speech(path):
    with wave.open(str(path), "rb") as reader:
        if (reader.getnchannels(), reader.getsampwidth(), reader.getframerate()) != (1, 2, RATE):
            raise ValueError
        samples = array("h", reader.readframes(reader.getnframes()))
    if sys.byteorder != "little":
        samples.byteswap()
    peak = max(map(abs, samples), default=0)
    if not peak:
        raise ValueError
    # 최대 20 dB 감쇠하되 이미 피크가 -24 dBFS 이하인 샘플은 그 음량을 유지한다.
    gain = min(1.0, max(0.1, 32768 * 10 ** (-24 / 20) / peak))
    return make_wav(round(sample * gain) for sample in samples)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8765", help="워커의 HTTP(S) 기본 주소")
    parser.add_argument("--token-file", default=os.environ.get("VOICE_SERVICE_TOKEN_FILE"))
    parser.add_argument("--speech-wav", type=Path, required=True, help="한국어 모노 16 kHz PCM16 WAV")
    parser.add_argument("--expected-word", required=True, help="저음량 전사에도 남아야 하는 단어")
    args = parser.parse_args()
    if not args.token_file or not args.expected_word.strip():
        parser.error("토큰 파일과 예상 단어를 지정하세요.")
    try:
        url = urlsplit(args.url)
        if url.scheme not in ("http", "https") or not url.hostname or url.username is not None:
            raise ValueError
        if url.query or url.fragment:
            raise ValueError
        port = url.port
        with Path(args.token_file).open("rb") as stream:
            raw = stream.read(8186)
        raw = raw.removesuffix(b"\r\n" if raw.endswith(b"\r\n") else b"\n")
        if not 1 <= len(raw) <= 8183 or not all(33 <= char <= 126 for char in raw):
            raise ValueError
        headers = {"Authorization": "Bearer " + raw.decode("ascii")}
        speech = quiet_speech(args.speech_wav)
    except (OSError, ValueError, EOFError, wave.Error):
        raise SystemExit("워커 주소, 토큰 파일 또는 한국어 WAV를 확인하세요.") from None

    def check(label, payload, expected):
        connection_type = (
            http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
        )
        conn = connection_type(url.hostname, port, timeout=120)
        try:
            prefix = url.path.rstrip("/")
            conn.request("GET", prefix + "/health", headers=headers)
            response = conn.getresponse()
            if response.status != 200:
                raise SystemExit(f"실패 ({label}) HTTP {response.status}")
            health = json.loads(response.read())
            if (
                not isinstance(health, dict)
                or health.get("status") != "ok"
                or health.get("transcription") != "redvoice-v2"
            ):
                raise SystemExit("발화별 기록 동의를 지원하는 STT 워커를 사용하세요.")
            conn.request(
                "POST",
                prefix + "/v2/transcribe",
                payload,
                {
                    **headers,
                    "Content-Type": "application/vnd.redvoice.wav-v2",
                    "X-RedVoice-Record": "0",
                },
            )
            response = conn.getresponse()
            if response.status != 200:
                raise SystemExit(f"실패 ({label}) HTTP {response.status}")
            result = json.loads(response.read())
            text = result.get("text") if isinstance(result, dict) else None
            if not isinstance(text, str) or not (expected in text if expected else text == ""):
                raise SystemExit(f"실패 ({label}) 전사 판정 불일치")
        except (OSError, ValueError, http.client.HTTPException):
            raise SystemExit(f"실패 ({label}) 연결 또는 JSON 응답 오류") from None
        finally:
            conn.close()
        print(f"통과 ({label})")

    for label, payload in noise_cases():
        check(label, payload, "")
    for attempt in (1, 2):
        check(f"저음량 음성 {attempt}", speech, args.expected_word.strip())


if __name__ == "__main__":
    main()
