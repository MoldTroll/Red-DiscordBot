"""로컬 GPU와 준비된 모델 캐시로 화자별 감정 미리 듣기 파일을 생성한다."""

import argparse
import io
import os
import wave
from pathlib import Path


TEXT = "정말 그런 일이 있었어? 나한테 조금 더 얘기해 줘."


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="WAV 파일을 저장할 새 폴더")
    args = parser.parse_args()
    if args.output.exists():
        parser.error("기존 샘플을 보호하기 위해 새 폴더를 지정해 주세요.")

    # 라이브러리가 설정을 읽기 전에 네트워크 접근을 차단한다.
    os.environ["HF_HUB_OFFLINE"] = "1"
    import torch
    from service_tts import PCM_RATE, QWEN_INSTRUCTIONS, QWEN_SPEAKERS, QwenBackend

    backend = QwenBackend()
    backend.load(allow_fast=False)
    args.output.mkdir(parents=True)
    for speaker in QWEN_SPEAKERS:
        backend.speaker = speaker
        for tone in QWEN_INSTRUCTIONS:
            torch.manual_seed(42)
            data = backend.synthesize(TEXT, tone)
            filename = f"{speaker}-{tone}.wav"
            with wave.open(io.BytesIO(data), "rb") as wav:
                count = wav.getnframes()
                frames = wav.readframes(count)
                if (
                    wav.getnchannels() != 1
                    or wav.getsampwidth() != 2
                    or wav.getframerate() != PCM_RATE
                    or len(frames) != count * 2
                    or not any(frames)
                ):
                    raise ValueError(f"미리 듣기 음성 형식이나 내용이 잘못되었습니다. {filename}")
            with (args.output / filename).open("xb") as out:
                out.write(data)
            print(f"{filename}  {count / PCM_RATE:.2f}s", flush=True)


if __name__ == "__main__":
    main()
