"""Piper Plus의 자모와 감정 공명 벡터로 한국어를 합성한다.

원 모델과 공명 알고리즘을 만든 watchpen의 https://github.com/wacthpen/piper-plus 참조.
모델 및 공명표는 비상업용으로만 무료이며 상업적 이용에는 저작자의 사전 허가가 필요하다.
"""

import argparse
import hashlib
import io
import json
import re
import tempfile
import textwrap
import unicodedata
import wave
from pathlib import Path
from urllib.request import urlopen


PIPER_SPEAKERS = ("nangdok", "seungwoo", "joyjjang", "seungchul", "소라", "지우")
EMOTIONS = {"neutral": None, "happy": "기쁨", "sad": "비탄", "angry": "분노"}
SAMPLE_TEXT = "정말 그런 일이 있었어? 나한테 조금 더 얘기해 줘."
DIRECTORY = Path(__file__).resolve().parent / "piper-plus"
SOURCE = (
    "https://raw.githubusercontent.com/wacthpen/piper-plus/"
    "5328ff7434caaa638cb85fe2835529634b108f70/"
)
MODEL = "piper-plus.onnx"
CONFIG = "piper-plus.onnx.json"
RESONANCE = "emotion/emotion_resonance.json"
ASSETS = {
    MODEL: (85556919, "763e9be8d923dbd0cb976f687d8cde1d399bd5d3876601562ea457fc89bebbf0"),
    CONFIG: (14911, "8abb714b26c23c11bea41e06f1a792c16a314dc6353141638bd87c87fbf9858e"),
    RESONANCE: (56744, "3ef573bca8548cacaf9930bc58cde32fd9eeb92a20f682d57bb837fb69645095"),
}
HANGUL = r"가-힣\u1100-\u1112\u1161-\u1175\u11a8-\u11c2"
LETTERS = ("에이 비 씨 디 이 에프 지 에이치 아이 제이 케이 엘 엠 " "엔 오 피 큐 알 에스 티 유 브이 더블유 엑스 와이 지").split()
RATE = 22050


class UnpronounceableText(ValueError):
    pass


def _verify(name, stream):
    size, digest = ASSETS[name]
    data = stream.read(size + 1)
    if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
        raise ValueError(f"Piper Plus 파일 검증 실패 ({name}). --prepare로 다시 준비하세요.")
    return data


def check_assets(directory=DIRECTORY):
    # 검증을 마친 바이트를 그대로 사용해 파일 교체 후 다른 모델을 여는 일을 막는다.
    assets = {}
    for name in ASSETS:
        try:
            with (directory / name).open("rb") as source:
                assets[name] = _verify(name, source)
        except OSError:
            raise ValueError(f"Piper Plus 파일을 읽을 수 없습니다 ({name}).") from None
    return assets


def _chunks(text):
    if not 0 < len(text) <= 200:
        raise UnpronounceableText("Piper Plus 입력 길이를 확인하세요.")
    text = unicodedata.normalize("NFKC", text)
    # 제어 토큰과 사용자 정의 유니코드 태그를 모델에 넘기지 않는다.
    text = re.sub(f"[^{HANGUL}a-zA-Z0-9,.!?]+", " ", text)
    text = re.sub(r"[a-z]", lambda m: LETTERS[ord(m[0]) - ord("a")], text.lower())
    text = text.translate(str.maketrans("0123456789", "영일이삼사오육칠팔구"))
    text = re.sub(r"([,.!?])[,.!?]+", r"\1", text)
    # 긴 입력은 어절 단위로 나누어 자모 수와 추론 메모리를 제한한다.
    chunks = [part for part in textwrap.wrap(text.strip(), 40) if re.search(f"[{HANGUL}]", part)]
    if not chunks or len(chunks) > 12:
        raise UnpronounceableText("Piper Plus로 읽을 수 있는 짧은 문장을 입력하세요.")
    return chunks


def _resonance(table, tone):
    layout = table["res"]
    vector = [0.0] * layout["길이"]
    if emotion := EMOTIONS[tone]:
        key = str(table["감정"][emotion])
        for name, values in (("노브", "노브표"), ("감정꼬리", "꼬리표")):
            spec = layout[name]
            for i, value in enumerate(table[values][key], spec["자리"]):
                vector[i] = value * spec["배수"]
    return vector


class PiperBackend:
    def __init__(self, speaker, directory=DIRECTORY):
        if speaker not in PIPER_SPEAKERS:
            raise ValueError("Piper Plus 화자를 확인하세요.")
        self.speaker = speaker
        self.directory = directory

    def load(self):
        assets = check_assets(self.directory)
        import onnxruntime as ort

        self.config = json.loads(assets[CONFIG])
        self.table = json.loads(assets[RESONANCE])
        options = ort.SessionOptions()
        options.intra_op_num_threads = 4
        options.add_session_config_entry("session.intra_op.allow_spinning", "0")
        self.session = ort.InferenceSession(
            assets[MODEL], sess_options=options, providers=["CPUExecutionProvider"]
        )

    def synthesize(self, text, tone):
        import numpy as np

        vocab = self.config["phoneme_id_map"]
        params = self.config["inference"]
        inputs = {
            "sid": np.array([self.config["speaker_id_map"][self.speaker]], dtype=np.int64),
            "res": np.array([_resonance(self.table, tone)], dtype=np.float32),
            "scales": np.array(
                [params["noise_scale"], params["length_scale"], params["noise_w"]],
                dtype=np.float32,
            ),
        }
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as wav:
            wav.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
            for chunk in _chunks(text):
                tokens = "^_" + "".join(c + "_" for c in unicodedata.normalize("NFD", chunk))
                ids = [index for c in tokens + "$" for index in vocab[c]]
                inputs["input"] = np.array([ids], dtype=np.int64)
                inputs["input_lengths"] = np.array([len(ids)], dtype=np.int64)
                audio = self.session.run(["output"], inputs)[0].ravel()
                if not 0 < audio.size <= RATE * 120 - wav.getnframes():
                    raise RuntimeError("Piper Plus 음성 길이를 확인하세요.")
                if not np.isfinite(audio).all():
                    raise RuntimeError("Piper Plus 음성 값이 올바르지 않습니다.")
                wav.writeframesraw((audio.clip(-1, 1) * 32767).astype("<i2").tobytes())
        return buffer.getvalue()


def _write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent) as staging:
        temp = Path(staging) / path.name
        temp.write_bytes(data)
        temp.replace(path)


def prepare(directory):
    print(__doc__)
    for name in ASSETS:
        path = directory / name
        try:
            with path.open("rb") as source:
                _verify(name, source)
        except (FileNotFoundError, ValueError):
            with urlopen(SOURCE + name, timeout=60) as response:
                _write(path, _verify(name, response))
    backend = PiperBackend(PIPER_SPEAKERS[0], directory)
    backend.load()
    for speaker in PIPER_SPEAKERS:
        backend.speaker = speaker
        for tone in EMOTIONS:
            path = directory / "previews" / f"{speaker}-{tone}.wav"
            _write(path, backend.synthesize(SAMPLE_TEXT, tone))
        print(f"{speaker} 미리듣기를 준비했습니다.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prepare", action="store_true", required=True, help="모델 및 미리듣기 준비")
    parser.add_argument("--directory", type=Path, default=DIRECTORY, help="모델을 저장할 폴더")
    prepare(parser.parse_args().directory)
